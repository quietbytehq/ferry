"""Keep a Windows VM's network settings across the network-card swap (e1000/e1000e -> VirtIO).

Windows sees the VirtIO card as a new adapter, so a static IP stays on the old, now invisible ("ghost") adapter.
Before the shutdown Ferry captures every adapter's settings through the guest agent; after the first boot on VirtIO
it finds each new adapter by its MAC address (Ferry keeps the MAC) and puts the settings back.

Everything here builds PowerShell text or parses its output; running it is the caller's job.
"""

from __future__ import annotations

import base64
import json
import re

CAPTURE_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = @()
foreach ($a in Get-NetAdapter | Where-Object { $_.MacAddress -and $_.Status -ne 'Disabled' }) {
  $i = $a.ifIndex
  $ip4 = Get-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4
  # active settings plus the stored ones: a card with no link (e.g. 'Disconnect' ticked) may hide them from the first
  $seen = @{}
  $addr = @(@(Get-NetIPAddress -InterfaceIndex $i) + @(Get-NetIPAddress -InterfaceIndex $i -PolicyStore PersistentStore) |
            Where-Object { $_.PrefixOrigin -eq 'Manual' -and -not $seen.ContainsKey($_.IPAddress) } |
            ForEach-Object { $seen[$_.IPAddress] = 1; @{ ip = $_.IPAddress; prefix = [int]$_.PrefixLength; family = [string]$_.AddressFamily } })
  $gw = @(@(Get-NetRoute -InterfaceIndex $i -DestinationPrefix '0.0.0.0/0') + @(Get-NetRoute -InterfaceIndex $i -DestinationPrefix '0.0.0.0/0' -PolicyStore PersistentStore) +
          @(Get-NetRoute -InterfaceIndex $i -DestinationPrefix '::/0') + @(Get-NetRoute -InterfaceIndex $i -DestinationPrefix '::/0' -PolicyStore PersistentStore) |
          ForEach-Object { $_.NextHop } | Select-Object -Unique)
  $dns4 = (Get-DnsClientServerAddress -InterfaceIndex $i -AddressFamily IPv4).ServerAddresses
  $dns6 = (Get-DnsClientServerAddress -InterfaceIndex $i -AddressFamily IPv6).ServerAddresses
  $cat = (Get-NetConnectionProfile -InterfaceIndex $i).NetworkCategory
  $out += @{ mac = $a.MacAddress; alias = $a.Name; pnp = [string]$a.PnPDeviceID; dhcp = [string]$ip4.Dhcp; addresses = $addr; gateways = @($gw);
             dns4 = @($dns4); dns6 = @($dns6); category = [string]$cat }
}
'FERRYNET=' + (ConvertTo-Json -InputObject @($out) -Depth 5 -Compress)
"""

REAPPLY_PS = r"""
$ErrorActionPreference = 'Continue'
$d = ConvertFrom-Json ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DATA__')))
$res = @()
# only the leftovers of the cards whose settings were saved; other hidden devices are not Ferry's to remove
$old = @(@($d) | ForEach-Object { $_.pnp } | Where-Object { $_ })
foreach ($g in @(Get-PnpDevice -Class Net -Status Unknown -ErrorAction SilentlyContinue)) {
  if ($old.Count -gt 0 -and $old -notcontains $g.InstanceId) { continue }
  & pnputil.exe /remove-device $g.InstanceId *> $null
  if ($LASTEXITCODE -eq 0) { $res += "GHOST_REMOVED $($g.FriendlyName)" } else { $res += "GHOST_KEPT $($g.FriendlyName)" }
}
function Mask([int]$p) { $b = ('1' * $p).PadRight(32, '0'); (0..3 | ForEach-Object { [Convert]::ToInt32($b.Substring($_ * 8, 8), 2) }) -join '.' }
foreach ($s in @($d)) {
  # IPv4 on DHCP with fixed IPv6 addresses: IPv4 is left alone, only the IPv6 addresses are put back
  $v6only = ($s.dhcp -eq 'Enabled')
  if ($v6only -and @($s.addresses | Where-Object { $_.family -eq 'IPv6' }).Count -eq 0) { $res += "DHCP $($s.mac)"; continue }
  $a = Get-NetAdapter | Where-Object { $_.MacAddress -eq $s.mac } | Select-Object -First 1
  if (-not $a) { $res += "NOTFOUND $($s.mac)"; continue }
  $i = $a.ifIndex
  $list = (@($s.addresses) | ForEach-Object { "$($_.ip)/$($_.prefix)" }) -join ','
  $done = $false
  try {
    if ($v6only) {
      Get-NetIPAddress -InterfaceIndex $i -AddressFamily IPv6 -ErrorAction SilentlyContinue | Where-Object { $_.PrefixOrigin -eq 'Manual' } |
        Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
    } else {
      Set-NetIPInterface -InterfaceIndex $i -Dhcp Disabled -ErrorAction Stop
      Get-NetIPAddress -InterfaceIndex $i -ErrorAction SilentlyContinue | Where-Object { $_.PrefixOrigin -ne 'WellKnown' } |
        Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
      Remove-NetRoute -InterfaceIndex $i -DestinationPrefix '0.0.0.0/0' -Confirm:$false -ErrorAction SilentlyContinue
    }
    $gw4 = @($s.gateways | Where-Object { $_ -match '^\d+\.' })[0]
    $gw6 = @($s.gateways | Where-Object { $_ -match ':' -and $_ -ne '::' })[0]
    foreach ($x in @($s.addresses)) {
      if ($v6only -and $x.family -ne 'IPv6') { continue }
      $p = @{ InterfaceIndex = $i; IPAddress = $x.ip; PrefixLength = [int]$x.prefix; ErrorAction = 'Stop' }
      if ($x.family -eq 'IPv4' -and $gw4) { $p.DefaultGateway = $gw4; $gw4 = $null }
      if ($x.family -eq 'IPv6' -and $gw6) { $p.DefaultGateway = $gw6; $gw6 = $null }
      New-NetIPAddress @p | Out-Null
    }
    $dns = @($s.dns4) + @($s.dns6) | Where-Object { $_ }
    if ($v6only) { $dns = @($s.dns6) | Where-Object { $_ } }
    if ($dns) { Set-DnsClientServerAddress -InterfaceIndex $i -ServerAddresses $dns -ErrorAction Stop }
    $res += "OK $($s.mac) $list"
    $done = $true
  } catch { $why = $_.Exception.Message }
  if (-not $done -and $v6only) { $res += "FAIL $($s.mac) $why" }
  if (-not $done -and -not $v6only) {
    # a card without link (cable unplugged, 'Disconnect' ticked) can refuse the cmdlets: netsh writes the stored settings
    $v4 = @($s.addresses | Where-Object { $_.family -eq 'IPv4' })
    $ok = $v4.Count -gt 0
    $gw = @($s.gateways | Where-Object { $_ -match '^\d+\.' })[0]
    $first = $true
    foreach ($x in $v4) {
      if ($first) {
        $cmd = @('interface', 'ipv4', 'set', 'address', "name=$i", 'source=static', "address=$($x.ip)", "mask=$(Mask $x.prefix)")
        if ($gw) { $cmd += "gateway=$gw" }
        $first = $false
      } else {
        $cmd = @('interface', 'ipv4', 'add', 'address', "name=$i", "address=$($x.ip)", "mask=$(Mask $x.prefix)")
      }
      & netsh.exe @cmd | Out-Null
      if ($LASTEXITCODE -ne 0) { $ok = $false }
    }
    $d4 = @($s.dns4 | Where-Object { $_ })
    for ($k = 0; $k -lt $d4.Count; $k++) {
      if ($k -eq 0) { & netsh.exe interface ipv4 set dnsservers "name=$i" source=static "address=$($d4[0])" register=primary validate=no | Out-Null }
      else { & netsh.exe interface ipv4 add dnsservers "name=$i" "address=$($d4[$k])" "index=$($k + 1)" validate=no | Out-Null }
      if ($LASTEXITCODE -ne 0) { $ok = $false }
    }
    if ($ok) { $res += "OK $($s.mac) $list (netsh)"; $done = $true } else { $res += "FAIL $($s.mac) $why" }
  }
  if ($done -and -not $v6only -and @($s.addresses | Where-Object { $_.family -eq 'IPv4' }).Count -gt 0) {
    # what Windows uses at the next boot or link-up: the interface's registry key. On a card without link netsh can
    # store the address yet leave DHCP on, so switch it off there and check the result
    $key = "HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\$($a.InterfaceGuid)"
    Set-ItemProperty -Path $key -Name EnableDHCP -Value 0 -Type DWord -ErrorAction SilentlyContinue
    $r = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue
    $want = @($s.addresses | Where-Object { $_.family -eq 'IPv4' } | ForEach-Object { $_.ip })
    $have = @($r.IPAddress)
    if ($r.EnableDHCP -ne 0 -or @($want | Where-Object { $have -notcontains $_ }).Count -gt 0) {
      $res = @($res | Where-Object { $_ -notlike "OK $($s.mac) *" })
      $res += "FAIL $($s.mac) Windows still has DHCP on or lacks $($want -join ',') after the change"
      $done = $false
    }
  }
  if ($done) {
    if ($s.category -in @('Private', 'Public')) {
      Set-NetConnectionProfile -InterfaceIndex $i -NetworkCategory $s.category -ErrorAction SilentlyContinue
    }
    if ($s.alias -and $a.Name -ne $s.alias -and -not (Get-NetAdapter -Name $s.alias -ErrorAction SilentlyContinue)) {
      Rename-NetAdapter -Name $a.Name -NewName $s.alias -ErrorAction SilentlyContinue
    }
  }
}
$res -join "`n"
"""


# Read-only: what Windows will use for each adapter (the interface's registry key, true even without link).
VERIFY_PS = r"""
$out = @()
foreach ($a in Get-NetAdapter | Where-Object { $_.MacAddress }) {
  $r = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\$($a.InterfaceGuid)" -ErrorAction SilentlyContinue
  $out += @{ mac = $a.MacAddress; dhcp = [int]$r.EnableDHCP; ips = @($r.IPAddress | Where-Object { $_ -and $_ -ne '0.0.0.0' }) }
}
'FERRYCHK=' + (ConvertTo-Json -InputObject @($out) -Depth 4 -Compress)
"""


def missing_settings(saved: list[dict], verify_out: str) -> list[str]:
    """MACs whose saved static IPv4 settings Windows doesn't hold (DHCP on, or an address missing)."""
    m = re.search(r"FERRYCHK=", verify_out or "")
    if not m:
        raise ValueError("no answer from the check inside Windows")
    data, _ = json.JSONDecoder().raw_decode(verify_out[m.end():].lstrip())
    now = {_mac(x.get("mac", "")): x for x in (data if isinstance(data, list) else [data])}
    bad = []
    for s in static_adapters(saved):
        want = [a["ip"] for a in s["addresses"] if a.get("family") == "IPv4"]
        if not want or s.get("dhcp") == "Enabled":      # IPv4 by DHCP: nothing fixed to look for in the registry
            continue
        cur = now.get(_mac(s["mac"]))
        ips = cur.get("ips") if cur else []
        ips = ips if isinstance(ips, list) else [ips]
        if not cur or int(cur.get("dhcp", 1)) != 0 or any(ip not in ips for ip in want):
            bad.append(s["mac"])
    return bad


def ps_command(script: str) -> list[str]:
    """A guest-agent command that runs a PowerShell script without any quoting problems."""
    # no progress records: PowerShell writes them to stderr as CLIXML, which the agent hands back with the output
    script = "$ProgressPreference = 'SilentlyContinue'\n" + script
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]


def _mac(m: str) -> str:
    return re.sub(r"[^0-9A-F]", "", str(m).upper())


def parse_capture(out: str) -> list[dict]:
    """The adapters from CAPTURE_PS output, with MACs in Windows form (AA-BB-…)."""
    m = re.search(r"FERRYNET=", out or "")
    if not m:
        raise ValueError("no network settings in the guest's answer")
    # only the JSON itself: anything after it (stderr, CLIXML progress records) is ignored
    data, _ = json.JSONDecoder().raw_decode(out[m.end():].lstrip())
    if isinstance(data, dict):
        data = [data]
    out_list = []
    for a in data or []:
        mac = _mac(a.get("mac", ""))
        if len(mac) != 12:
            continue
        def lst(v):
            return [x for x in (v if isinstance(v, list) else [v]) if x not in (None, "")]
        addrs = [x for x in lst(a.get("addresses")) if isinstance(x, dict) and x.get("ip")]
        out_list.append({
            "mac": "-".join(mac[i:i + 2] for i in range(0, 12, 2)),
            "alias": str(a.get("alias") or ""),
            "pnp": str(a.get("pnp") or ""),
            "dhcp": str(a.get("dhcp") or ""),
            "addresses": [{"ip": str(x["ip"]), "prefix": int(x.get("prefix") or 0), "family": str(x.get("family") or "")}
                          for x in addrs],
            "gateways": [str(g) for g in lst(a.get("gateways"))],
            "dns4": [str(x) for x in lst(a.get("dns4"))],
            "dns6": [str(x) for x in lst(a.get("dns6"))],
            "category": str(a.get("category") or ""),
        })
    return out_list


def _v6_fixed(a: dict) -> bool:
    return any(x.get("family") == "IPv6" for x in a.get("addresses") or [])


def static_adapters(saved: list[dict]) -> list[dict]:
    """Adapters with settings to put back: IPv4 not on DHCP, or fixed IPv6 addresses beside an IPv4 on DHCP."""
    return [a for a in saved if a.get("addresses") and (a.get("dhcp") != "Enabled" or _v6_fixed(a))]


def reapply_script(saved: list[dict]) -> str:
    data = base64.b64encode(json.dumps(saved).encode()).decode()
    return REAPPLY_PS.replace("__DATA__", data)


def parse_reapply(out: str) -> tuple[list[str], list[str]]:
    """(lines that went well, problems)."""
    good, bad = [], []
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        word = ln.split(" ", 1)[0]
        if word in ("OK", "DHCP", "GHOST_REMOVED"):
            good.append(ln)
        elif word in ("FAIL", "NOTFOUND", "GHOST_KEPT"):
            bad.append(ln)
    return good, bad


def describe(saved: list[dict]) -> str:
    """Human summary, also what the user types in by hand if the reapply fails."""
    parts = []
    for a in saved:
        if not a.get("addresses") or (a.get("dhcp") == "Enabled" and not _v6_fixed(a)):
            parts.append(f"{a['alias'] or a['mac']}: DHCP")
            continue
        v6only = a.get("dhcp") == "Enabled"
        ips = ("IPv4 by DHCP, " if v6only else "") + ", ".join(
            f"{x['ip']}/{x['prefix']}" for x in a["addresses"] if not v6only or x.get("family") == "IPv6")
        gw = ", ".join(a.get("gateways") or []) or "none"
        dns = ", ".join((a.get("dns4") or []) + (a.get("dns6") or [])) or "none"
        parts.append(f"{a['alias'] or a['mac']} ({a['mac']}): {ips}, gateway {gw}, DNS {dns}")
    return "; ".join(parts) or "no adapters"
