# Check OCI availability domain mapping

`oci_ad_map.py` maps a tenancy's logical OCI availability domains (AD-1, AD-2, and AD-3) to their physical AD labels. It launches three temporary Oracle Linux VMs in parallel in an existing regional subnet. Each VM queries IMDSv2 at boot, and the script reads the result through the OCI serial console history API. The script uses a temporary local key pair to create the console connection resource. It needs no guest SSH session, public IPv4 address, or inbound SSH rule.

## Requirements

- Python 3.9 or later, the OCI Python SDK, and `ssh-keygen`.
- An [OCI API signing key and SDK configuration profile](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm).
- An existing VCN and regional subnet in a region with three ADs. Provide the OCID of the compute compartment where the probes will run. The tenancy needs quota and capacity for three concurrent probes.

## Required OCI IAM access

The probes, subnet, and VCN can each be in a different compartment in the same tenancy. Scope each grant to the compartment that contains the resource.

- **`ProbeCompute`** contains the temporary instances, boot volumes, and console resources. Pass its OCID as `--compartment-id`.
- **`ProbeSubnet`** owns the regional subnet passed as `--subnet-id` and the primary VNICs created in that subnet.
- **`SharedVCN`** owns the VCN passed as `--vcn-id`. The script checks that OCID against the VCN ID returned by `GetSubnet`. A separate VCN-compartment grant is unnecessary when the caller already has the VCN OCID.

Attach the example policy at the tenancy root and grant it to the group containing the OCI user whose API signing key the script uses. Replace `ADMappingUsers` with your group name and use actual compartment names in the policy. For a group in a non-default identity domain, use the domain-qualified name, such as `'DomainName'/'ADMappingUsers'`. If the compute and subnet resources share a compartment, use that name for both placeholders. [OCI VNIC compartment rules](https://docs.oracle.com/en-us/iaas/Content/Network/Tasks/managingVNICs.htm)

```text
Allow group ADMappingUsers to inspect compartments in tenancy
Allow group ADMappingUsers to manage instance-family in compartment ProbeCompute
Allow group ADMappingUsers to use volume-family in compartment ProbeCompute
Allow group ADMappingUsers to use virtual-network-family in compartment ProbeSubnet
```

| Grant | What the script uses it for |
| --- | --- |
| `inspect compartments` in the tenancy | Lists the tenancy's AD names with `ListAvailabilityDomains`. |
| `manage instance-family` in the probe compartment | Lists shapes and images, launches and terminates instances, and creates, reads, and deletes console connections and console histories. |
| `use volume-family` in the probe compartment | Covers volume access in Oracle's launch and termination policy. The launch uses an image and its generated boot volume. |
| `use virtual-network-family` in `ProbeSubnet` | Reads the subnet through `GetSubnet` and grants the subnet and VNIC permissions used to launch and terminate the probes. The VNIC attachment belongs to the instance compartment. |

If the same group also needs to look up the VCN OCID through the API or CLI, grant this discovery permission in the VCN's own compartment.

```text
Allow group ADMappingUsers to read vcns in compartment SharedVCN
```

The example uses Oracle's compartment-scoped family grants. It grants more than the individual API permissions used by the script. Use a dedicated probe compartment to scope instance management. The policy principal is the caller. The guest's local IMDSv2 call uses the IMDS header and requires no instance-principal policy or dynamic group.

Oracle's general instance-launch policy also includes `Allow group ADMappingUsers to read app-catalog-listing in tenancy`. This script selects an Oracle Linux platform image through `ListImages` and makes no catalog calls. Oracle's per-operation `LaunchInstance` permissions omit the catalog grant, although its resource-level policy table includes it. Treat the grant as a compatibility option if your launch requires catalog access.

References: [OCI instance launch policy](https://docs.oracle.com/en-us/iaas/Content/Identity/Concepts/commonpolicies.htm), [Core Services IAM permissions](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm), and [IAM permissions for listing availability domains](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/iampolicyreference.htm).

## Run

```bash
python3 -m pip install oci

python3 oci_ad_map.py \
  --region us-ashburn-1 \
  --vcn-id "$VCN_OCID" \
  --subnet-id "$SUBNET_OCID" \
  --compartment-id "$COMPARTMENT_OCID" \
  --plan
```

Remove `--plan` to launch the probes. Use `--profile` to select a named OCI profile. Pass `--compartment-id` even when the probes and subnet share a compartment. The script sends progress to stderr and writes the JSON report to stdout. It attempts to terminate the probes and their boot volumes even if collection fails. Check each row's `cleanup` and `cleanup_errors` fields if a run fails. Temporary OCI resources can incur charges.

The report uses `availabilityDomain` for `logical_ad`, `ociAdName` for `physical_ad`, and the primary VNIC's address for `logical_ip`. The documented IMDS schema has no physical host IP field, so `physical_ip` defaults to `null`. If your environment exposes a host IP as a top-level IMDS field, pass its location using `--physical-ip-source instance:FIELD` or `--physical-ip-source vnic:FIELD`. [OCI instance metadata reference](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/gettingmetadata.htm)
