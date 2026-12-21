# Check OCI availability domain mapping

`oci_ad_map.py` maps a tenancy's logical OCI availability domains (AD-1, AD-2, and AD-3) to their physical AD labels. It launches three temporary Oracle Linux VMs in parallel in an existing regional subnet. Each VM queries IMDSv2 at boot, and the script reads the result through the OCI serial console history API. The script uses a temporary local key pair to create the console connection resource. It needs no guest SSH session, public IPv4 address, or inbound SSH rule.

## Requirements

- Python 3.9 or later, the OCI Python SDK, and `ssh-keygen`.
- An [OCI API signing key and SDK configuration profile](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm).
- An existing VCN and regional subnet in a region with three ADs. The tenancy needs quota and capacity for three concurrent probes.

## Required OCI IAM access

Grant the following policy statements to a group containing the OCI user whose API signing key the script uses. Attach the policy where it can grant access to both compartments. Replace `ADMappingUsers`, `ProbeCompute`, and `ProbeNetwork` with your group and compartment names. For groups in a non-default identity domain, use the domain-qualified group name, such as `'DomainName'/'ADMappingUsers'`. Use the same compartment name on the compute and network statements when both resources are in one compartment.

```text
Allow group ADMappingUsers to inspect compartments in tenancy
Allow group ADMappingUsers to read app-catalog-listing in tenancy
Allow group ADMappingUsers to manage instance-family in compartment ProbeCompute
Allow group ADMappingUsers to use volume-family in compartment ProbeCompute
Allow group ADMappingUsers to use virtual-network-family in compartment ProbeNetwork
```

| Grant | What the script uses it for |
| --- | --- |
| `inspect compartments` in the tenancy | Lists the tenancy's AD names with `ListAvailabilityDomains`. |
| `read app-catalog-listing` in the tenancy | Covers the catalog read in Oracle's instance launch policy. |
| `manage instance-family` in the probe compartment | Lists shapes and images, launches and terminates instances, and creates, reads, and deletes console connections and console histories. |
| `use volume-family` in the probe compartment | Covers volume access in Oracle's launch and termination policy. The launch uses an image and its generated boot volume. |
| `use virtual-network-family` in the subnet compartment | Reads the subnet and covers primary VNIC creation, attachment, and removal. |

The example uses Oracle's compartment-scoped family grants. It grants more than the individual API permissions used by the script. Use a dedicated probe compartment to scope instance management. The policy principal is the caller. The guest's local IMDSv2 call uses the IMDS header and requires no instance-principal policy or dynamic group.

References: [OCI instance launch policy](https://docs.oracle.com/en-us/iaas/Content/Identity/Concepts/commonpolicies.htm), [Core Services IAM permissions](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm), and [IAM permissions for listing availability domains](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/iampolicyreference.htm).

## Run

```bash
python3 -m pip install oci

python3 oci_ad_map.py \
  --region us-ashburn-1 \
  --vcn-id "$VCN_OCID" \
  --subnet-id "$SUBNET_OCID" \
  --plan
```

Remove `--plan` to launch the probes. Use `--profile` to select a named OCI profile and `--compartment-id` to place the probes outside the subnet's compartment. The script sends progress to stderr and writes the JSON report to stdout. It attempts to terminate the probes and their boot volumes even if collection fails. Check each row's `cleanup` and `cleanup_errors` fields if a run fails. Temporary OCI resources can incur charges.

The report uses `availabilityDomain` for `logical_ad`, `ociAdName` for `physical_ad`, and the primary VNIC's address for `logical_ip`. The documented IMDS schema has no physical host IP field, so `physical_ip` defaults to `null`. If your environment exposes a host IP as a top-level IMDS field, pass its location using `--physical-ip-source instance:FIELD` or `--physical-ip-source vnic:FIELD`. [OCI instance metadata reference](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/gettingmetadata.htm)
