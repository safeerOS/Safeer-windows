# Safeer Scit: ob odstranitvi vrne DNS vmesnikov, ki kazejo na Scit (127.0.0.1), na DHCP in odstrani nalogo SafeerScitDns.
# Brez tega bi po odstranitvi ostal DNS 127.0.0.1 brez razresevalnika = brez interneta.
$ErrorActionPreference = 'SilentlyContinue'
Get-NetAdapter -Physical | ForEach-Object {
    $naslovi = (Get-DnsClientServerAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4).ServerAddresses
    if ($naslovi -contains '127.0.0.1') { Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ResetServerAddresses }
}
Clear-DnsClientCache
Unregister-ScheduledTask -TaskName 'SafeerScitDns' -Confirm:$false
Remove-Item -LiteralPath (Join-Path $env:ProgramData 'Safeer\ScitDns') -Recurse -Force
