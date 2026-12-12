"""Pre-flight checks: everything that must be true before a single byte moves.

The space math is kept in pure functions so it can be unit-tested without a
hypervisor.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import VMSpec, human

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str


@dataclass
class SpaceInputs:
    target_free: int          # free bytes on the destination storage
    staging_free: int         # free bytes in the staging dir on the destination host
    same_filesystem: bool     # staging dir sits on the same filesystem as the target storage
    keep_staging: bool = False
    margin: float = 0.10      # safety margin, 10% by default
    thin_target: bool = False # target storage is thin (lvmthin, zfs, qcow2 dir)
    use_used_size: bool = False  # trust the source's real usage instead of provisioned size
    no_staging: bool = False     # disks stream straight into the target volumes


@dataclass
class SpaceNeed:
    target: int
    staging: int
    combined: int | None = None   # when staging and target share a filesystem


def space_need(spec: VMSpec, s: SpaceInputs) -> SpaceNeed:
    """How many bytes the destination needs.

    * Target: the full provisioned size (safe even for thin storage, since a
      guest can fill its disk), or the real used size if --use-used-size.
    * Staging: disks are pulled and imported one at a time and the staged copy
      is deleted after verification, so staging only needs the largest disk,
      unless --keep-staging keeps them all.
    """
    m = 1 + s.margin
    sizes = [d.capacity_bytes for d in spec.disks]
    if s.use_used_size:
        sizes_target = [d.used_bytes if d.used_bytes is not None else d.capacity_bytes for d in spec.disks]
    else:
        sizes_target = sizes
    target = int(sum(sizes_target) * m)
    # staging downloads are written sparse, but plan for the worst case
    staging = 0 if s.no_staging else int((sum(sizes) if s.keep_staging else max(sizes, default=0)) * m)
    combined = target + staging if s.same_filesystem else None
    return SpaceNeed(target, staging, combined)


def space_checks(spec: VMSpec, s: SpaceInputs) -> list[Check]:
    need = space_need(spec, s)
    checks = []
    if need.combined is not None:
        st = OK if s.target_free >= need.combined else FAIL
        checks.append(Check("Destination space (storage + staging, same filesystem)", st,
                            f"need {human(need.combined)}, free {human(s.target_free)}"))
    else:
        st = OK if s.target_free >= need.target else FAIL
        checks.append(Check("Destination storage space", st, f"need {human(need.target)}, free {human(s.target_free)}"))
        if s.no_staging:
            checks.append(Check("Staging space on destination host", OK, "not needed: disks stream straight into the storage"))
        else:
            st = OK if s.staging_free >= need.staging else FAIL
            checks.append(Check("Staging space on destination host", st, f"need {human(need.staging)}, free {human(s.staging_free)}"))
    if s.thin_target and not s.use_used_size and spec.total_used < spec.total_provisioned:
        checks.append(Check("Thin provisioning", OK,
                            f"guest currently uses ~{human(spec.total_used)} of {human(spec.total_provisioned)}; "
                            "space was checked against the full size so the guest can grow"))
    return checks


def source_checks(spec: VMSpec, allow_shutdown: bool) -> list[Check]:
    checks = []
    if spec.power_state == "off":
        checks.append(Check("Source VM powered off", OK, "cold migration, consistent disks"))
    elif allow_shutdown:
        checks.append(Check("Source VM powered off", WARN, f"VM is {spec.power_state}; Ferry will shut it down first"))
    else:
        checks.append(Check("Source VM powered off", FAIL, f"VM is {spec.power_state}; power it off or pass --shutdown"))
    checks.append(Check("No snapshots", FAIL if spec.has_snapshots else OK,
                        "delete/consolidate snapshots first" if spec.has_snapshots else "none"))
    checks.append(Check("Has disks", OK if spec.disks else FAIL, f"{len(spec.disks)} disk(s), {human(spec.total_provisioned)} provisioned"))
    for w in spec.warnings:
        checks.append(Check("Source compatibility", FAIL, w))
    return checks


@dataclass
class PreflightResult:
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.status != FAIL for c in self.checks)

    def add(self, *checks: Check) -> None:
        self.checks.extend(checks)


def identity_checks(selected: list[VMSpec], inventory: list[VMSpec], keep_mac: bool) -> tuple[set[str], list[Check]]:
    """Ferry finds a source VM by its name, so a name that two VMs share can't be migrated safely (audit M11).
    Returns (names to leave out, checks to show). Also warns when two chosen VMs would keep the same MAC address."""
    from collections import Counter

    count = Counter(v.name for v in inventory)
    twice = {v.name for v in selected if count[v.name] > 1}
    checks = [Check(n, FAIL, f"{count[n]} VMs on the source are called '{n}'. Ferry finds a VM by its name and can't "
                             "tell them apart: rename one on the source, refresh the list, then try again")
              for n in sorted(twice)]
    if keep_mac:
        owners: dict[str, list[str]] = {}
        for v in selected:
            for n in v.nics:
                if n.mac:
                    owners.setdefault(n.mac.lower(), []).append(v.name)
        for mac, names in sorted(owners.items()):
            if len(set(names)) > 1:
                checks.append(Check("Same MAC address in two VMs", WARN,
                                    f"{mac} is used by {', '.join(sorted(set(names)))} (clones?). With 'Keep the same "
                                    "MAC addresses' on they clash when both run on one network: migrate one of them, "
                                    "or untick that option"))
    return twice, checks
