#!/usr/bin/env python3
"""Map OCI AD-1, AD-2, and AD-3 using temporary instances and IMDSv2.

Requires Python 3.9+, the OCI Python SDK (pip install oci), ssh-keygen, and
an OCI API-key profile. The caller needs shape/image and network discovery,
instance launch/termination, and console connection/history permissions.
The compute compartment defaults to the subnet's compartment.

Progress goes to stderr and the report goes to stdout. Cleanup runs even
after a failed probe. Running the probes can incur OCI charges.
Use --plan to validate the inputs and preview the three launches.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from ipaddress import ip_address
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time
from uuid import uuid4

import oci
from oci.core import models
from oci.exceptions import ServiceError
from oci.pagination import list_call_get_all_results

CONSOLE_HISTORY_BYTES = 1024 * 1024

GUEST_PROBE = r'''#!/bin/bash
exec /usr/libexec/platform-python - <<'PYTHON'
import json
import time
from urllib.request import build_opener, ProxyHandler, Request

root, marker, source, key = SETTINGS
opener = build_opener(ProxyHandler({}))

def get(path):
    request = Request(root + path, headers={"Authorization": "Bearer Oracle"})
    with opener.open(request, timeout=5) as response:
        return json.load(response)

for _ in range(12):
    try:
        instance = get("instance/")
        vnic, = get("vnics/")  # LaunchInstance creates one primary VNIC.
        address = vnic.get("privateIp")
        if not address or address == "null":
            address = (vnic.get("ipv6Addresses") or [""])[0].split("/")[0]
        if not address:
            raise ValueError("Primary VNIC address is missing")
        physical_ip = {"instance": instance, "vnic": vnic}.get(source, {}).get(key)
        record = {
            "instance_id": instance["id"],
            "logical_ad": instance["availabilityDomain"],
            "physical_ad": instance["ociAdName"],
            "logical_ip": address,
            "physical_ip": physical_ip,
        }
        break
    except Exception as error:
        last_error = type(error).__name__
        time.sleep(5)
else:
    record = {"error": "IMDSv2 probe failed (" + last_error + ")"}

with open("/dev/console", "w") as console:
    console.write("\n" + marker + json.dumps(record) + "\n")
PYTHON
'''


def list_all(operation, *args, **kwargs):
    return list_call_get_all_results(operation, *args, **kwargs).data


def shape_size(shape):
    if shape.shape == "VM.Standard.E2.1.Micro":
        return 0.125, 1.0
    if not shape.is_flexible:
        return shape.ocpus, shape.memory_in_gbs
    ocpus = shape.ocpu_options.min
    memory = shape.memory_options
    return ocpus, max(memory.min_in_g_bs or 0, (memory.min_per_ocpu_in_gbs or 0) * ocpus)


def plan_probe(compute, compartment, ad):
    shapes = list_all(compute.list_shapes, compartment, availability_domain=ad)
    candidates = [
        (shape_size(shape), shape.shape, shape)
        for shape in shapes
        if shape.shape.startswith("VM.Standard.")
    ]
    candidates = [candidate for candidate in candidates if all(candidate[0])]
    candidates.sort(key=lambda candidate: candidate[:2])
    for (ocpus, memory), _, shape in candidates:
        images = list_all(
            compute.list_images, compartment, shape=shape.shape,
            operating_system="Oracle Linux", lifecycle_state="AVAILABLE",
            sort_by="TIMECREATED", sort_order="DESC",
        )
        for image in images:
            if (image.compartment_id is None
                    and image.display_name.startswith("Oracle-Linux-8.")
                    and "minimal" not in image.display_name.lower()):
                return {
                    "requested_ad": ad, "shape": shape.shape, "ocpus": ocpus,
                    "memory_gb": memory, "flex": bool(shape.is_flexible),
                    "image_id": image.id, "image_name": image.display_name,
                }
    raise RuntimeError(f"{ad} has no listed standard VM shape with an Oracle Linux 8 platform image")


def check_wait(deadline, stop, description, seconds=0):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Timed out waiting for {description}")
    if stop.wait(min(remaining, seconds)):
        raise InterruptedError("Interrupted")


def progress(name, message):
    print(f"{name}: {message}", file=sys.stderr, flush=True)


def wait_for_state(read, wanted, failures, deadline, stop, description, name=None):
    previous = None
    last_update = 0
    while True:
        check_wait(deadline, stop, description)
        state = read().data.lifecycle_state
        now = time.monotonic()
        if name and (state != previous or now - last_update >= 30):
            progress(name, f"{description} is {state}")
            previous, last_update = state, now
        if state == wanted:
            return
        if state in failures:
            raise RuntimeError(f"{description} entered {state}")
        check_wait(deadline, stop, description, seconds=3)


def delete_resource(action, resource_id, errors, **kwargs):
    for delay in (2, 4, 8, 0):
        try:
            action(resource_id, **kwargs)
            return True
        except ServiceError as error:
            if error.status == 404 and error.code == "NotFound":
                return True
            if delay and error.status == 409 and error.code in {"Conflict", "IncorrectState"}:
                time.sleep(delay)
                continue
            errors.append(f"{action.__name__} {resource_id}: {error.code} ({error.status})")
        except Exception as error:
            errors.append(f"{action.__name__} {resource_id}: {error}")
        return False


def read_probe(compute, instance_id, name, marker, deadline, stop, cleanup_errors):
    progress(name, "waiting for the IMDSv2 report on the serial console")
    last_update = time.monotonic()
    pending = "IMDSv2 report on serial console"
    while True:
        check_wait(deadline, stop, pending)
        history = compute.capture_console_history(
            models.CaptureConsoleHistoryDetails(instance_id=instance_id),
            opc_retry_token=str(uuid4()),
        ).data
        try:
            wait_for_state(
                lambda: compute.get_console_history(history.id),
                "SUCCEEDED", {"FAILED", "DELETED"}, deadline, stop, "console history",
            )
            # OCI's default download can stop before cloud-init runs the probe.
            response = compute.get_console_history_content(history.id, length=CONSOLE_HISTORY_BYTES)
            content = response.data
            if not isinstance(content, bytes):
                try:
                    content = content.content
                finally:
                    response.data.close()
            for line in content.decode("utf-8", errors="replace").splitlines():
                if line.startswith(marker):
                    try:
                        record, _ = json.JSONDecoder().raw_decode(line[len(marker):])
                        return record
                    except json.JSONDecodeError:
                        # A capture can end partway through the guest's write.
                        pending = "complete IMDSv2 report on serial console"
            now = time.monotonic()
            if now - last_update >= 30:
                progress(name, f"guest report pending, latest console capture has {len(content)} bytes")
                last_update = now
        finally:
            delete_resource(compute.delete_console_history, history.id, cleanup_errors)
        check_wait(deadline, stop, pending, seconds=12)


def run_probe(config, plan, name, compartment, subnet_id, ipv6_only,
              public_key, physical_source, timeout, stop):
    compute = oci.core.ComputeClient(config, timeout=(10, 30))
    row = {**plan, "instance_name": name, "cleanup": "not_created"}
    errors = []
    instance_id = connection_id = None
    deadline = time.monotonic() + timeout
    marker = f"OCI-AD-MAP-{name} "
    source, _, key = (physical_source or "").partition(":")
    imds_host = "[fd00:c1::a9fe:a9fe]" if ipv6_only else "169.254.169.254"
    settings = (f"http://{imds_host}/opc/v2/", marker, source, key)
    user_data = base64.b64encode(
        GUEST_PROBE.replace("SETTINGS", repr(settings)).encode("utf-8")
    ).decode("ascii")
    try:
        check_wait(deadline, stop, "launch")
        details = models.LaunchInstanceDetails(
            availability_domain=plan["requested_ad"],
            compartment_id=compartment,
            display_name=name,
            shape=plan["shape"],
            source_details=models.InstanceSourceViaImageDetails(image_id=plan["image_id"]),
            create_vnic_details=models.CreateVnicDetails(
                subnet_id=subnet_id, assign_public_ip=False, assign_ipv6_ip=ipv6_only,
            ),
            instance_options=models.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
            metadata={"user_data": user_data, "ssh_authorized_keys": public_key},
        )
        if plan["flex"]:
            details.shape_config = models.LaunchInstanceShapeConfigDetails(
                ocpus=plan["ocpus"], memory_in_gbs=plan["memory_gb"],
            )
        progress(name, f"launching {plan['shape']} in {plan['requested_ad']}")
        row["cleanup"] = "launch_unconfirmed"
        instance = compute.launch_instance(details, opc_retry_token=str(uuid4())).data
        instance_id = instance.id
        row["instance_id"] = instance_id
        row["cleanup"] = "pending"
        wait_for_state(
            lambda: compute.get_instance(instance_id), "RUNNING",
            {"TERMINATED", "TERMINATING", "STOPPED"}, deadline, stop, "instance", name,
        )
        connection = compute.create_instance_console_connection(
            models.CreateInstanceConsoleConnectionDetails(
                instance_id=instance_id, public_key=public_key,
            ),
            opc_retry_token=str(uuid4()),
        ).data
        connection_id = connection.id
        wait_for_state(
            lambda: compute.get_instance_console_connection(connection_id), "ACTIVE",
            {"FAILED", "DELETED", "DELETING"}, deadline, stop, "console connection", name,
        )
        report = read_probe(compute, instance_id, name, marker, deadline, stop, errors)
        if "error" in report:
            raise RuntimeError(report["error"])
        if report["instance_id"] != instance_id or report["logical_ad"] != plan["requested_ad"]:
            raise ValueError("IMDS instance ID or logical AD did not match the launch")
        if not report["physical_ad"]:
            raise ValueError("IMDS did not return ociAdName")
        report["logical_ip"] = str(ip_address(report["logical_ip"]))
        if report["physical_ip"]:
            report["physical_ip"] = str(ip_address(report["physical_ip"]))
        else:
            report["physical_ip"] = None
        row.update(report)
        progress(name, f"{report['logical_ad']} -> {report['physical_ad']}, IP {report['logical_ip']}")
        if physical_source and row["physical_ip"] is None:
            row["error"] = f"IMDS did not return the requested physical IP at {physical_source}"
    except ServiceError as error:
        if row["cleanup"] == "launch_unconfirmed" and error.status < 500:
            row["cleanup"] = "not_created"
        row["error"] = f"OCI {error.operation_name}: {error.code} ({error.status}) {error.message}"
    except Exception as error:
        row["error"] = str(error)
    finally:
        if "error" in row:
            progress(name, row["error"])
        if connection_id:
            delete_resource(compute.delete_instance_console_connection, connection_id, errors)
        if instance_id:
            submitted = delete_resource(
                compute.terminate_instance, instance_id, errors, preserve_boot_volume=False,
            )
            row["cleanup"] = "termination_requested" if submitted else "termination_failed"
            if submitted:
                try:
                    wait_for_state(
                        lambda: compute.get_instance(instance_id), "TERMINATED", set(),
                        time.monotonic() + 180, Event(), "instance cleanup", name,
                    )
                    row["cleanup"] = "terminated"
                except Exception as error:
                    errors.append(f"Could not confirm termination of {instance_id}: {error}")
        if errors:
            row["cleanup_errors"] = errors
    return row


def public_key():
    with tempfile.TemporaryDirectory(prefix="oci-ad-map-") as directory:
        key_file = Path(directory) / "probe"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-f", str(key_file)],
            check=True, timeout=30,
        )
        return key_file.with_suffix(".pub").read_text().strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vcn-id", required=True, help="Existing VCN OCID")
    parser.add_argument("--subnet-id", required=True, help="Existing regional subnet OCID")
    parser.add_argument("--compartment-id", help="Probe compartment (default: subnet compartment)")
    parser.add_argument("--region", help="OCI region (default: profile region)")
    parser.add_argument("--profile", default="DEFAULT")
    parser.add_argument("--config-file", default="~/.oci/config")
    parser.add_argument("--plan", action="store_true", help="Discover placement without launching")
    parser.add_argument("--timeout", type=int, default=600, help="Seconds per probe (default: 600)")
    parser.add_argument(
        "--physical-ip-source", metavar="{instance,vnic}:FIELD",
        help="Known top-level IMDS field containing a host IP; defaults to reporting null",
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.physical_ip_source and not re.fullmatch(
        r"(instance|vnic):[A-Za-z_][A-Za-z0-9_-]*", args.physical_ip_source
    ):
        parser.error("--physical-ip-source must be instance:FIELD or vnic:FIELD")

    config = oci.config.from_file(args.config_file, args.profile)
    if args.region:
        config["region"] = args.region
    network = oci.core.VirtualNetworkClient(config)
    subnet = network.get_subnet(args.subnet_id).data
    if subnet.vcn_id != args.vcn_id:
        raise ValueError("The subnet does not belong to the specified VCN")
    if subnet.availability_domain:
        raise ValueError("The subnet is AD-specific. Provide a regional subnet.")
    if subnet.lifecycle_state != "AVAILABLE":
        raise ValueError(f"The subnet is {subnet.lifecycle_state}")
    compartment = args.compartment_id or subnet.compartment_id
    ipv6_only = not (subnet.cidr_block or subnet.ipv4_cidr_blocks)
    identity = oci.identity.IdentityClient(config)
    domains = list_all(identity.list_availability_domains, config["tenancy"])
    names = sorted(
        (domain.name for domain in domains if re.search(r"-AD-[123]$", domain.name)),
        key=lambda name: name[-1],
    )
    if [name[-1] for name in names] != ["1", "2", "3"]:
        raise ValueError("Select a region with tenancy AD-1, AD-2, and AD-3")

    compute = oci.core.ComputeClient(config)
    plans = [plan_probe(compute, compartment, name) for name in names]
    result = {
        "region": config["region"], "vcn_id": args.vcn_id, "subnet_id": args.subnet_id,
        "compartment_id": compartment, "physical_ip_source": args.physical_ip_source,
    }
    if args.plan:
        print(json.dumps({**result, "plan": plans}, indent=2))
        return 0

    key = public_key()
    run_name = f"ad-map-{uuid4().hex[:12]}"
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda _signum, _frame: stop.set())
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(
                run_probe, config, plan, f"{run_name}-ad-{index}", compartment,
                args.subnet_id, ipv6_only, key, args.physical_ip_source, args.timeout, stop,
            )
            for index, plan in enumerate(plans, 1)
        ]
        rows = [future.result() for future in futures]
    print(json.dumps({**result, "run_name": run_name, "mappings": rows}, indent=2))
    if stop.is_set():
        return 130
    return int(any("error" in row or "cleanup_errors" in row for row in rows))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Exception, KeyboardInterrupt) as error:
        print(f"oci_ad_map: {error or 'Interrupted'}", file=sys.stderr)
        sys.exit(130 if isinstance(error, KeyboardInterrupt) else 1)
