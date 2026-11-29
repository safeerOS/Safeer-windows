# Safeer Scit: enkratna namestitev naloge SafeerScitDns (namestitveni program kot skrbnik; ustvarjeno iz core/os_scit_windows._namesti_ps - ne urejaj rocno)
$ErrorActionPreference='Stop'
$mapa = Join-Path $env:ProgramData 'Safeer\ScitDns'
New-Item -ItemType Directory -Force -Path $mapa | Out-Null
icacls $mapa /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' 'Users:(OI)(CI)RX' | Out-Null
$skripta = Join-Path $mapa 'scit-dns.ps1'
[IO.File]::WriteAllBytes($skripta, [Convert]::FromBase64String('JEVycm9yQWN0aW9uUHJlZmVyZW5jZSA9ICdTdG9wJwokbWFwYSA9IEpvaW4tUGF0aCAkZW52OlByb2dyYW1EYXRhICdTYWZlZXJcU2NpdERucycKJHphaHRldmEgPSBKb2luLVBhdGggJG1hcGEgJ3phaHRldmEudHh0JwokdnJzdGljYSA9IEdldC1Db250ZW50IC1MaXRlcmFsUGF0aCAkemFodGV2YSAtVG90YWxDb3VudCAxCmlmICgkdnJzdGljYSAtbWF0Y2ggJ14oU0VUfFJFU0VUKSAoWzAtOV17MSw2fSkkJykgewogICAgJHVrYXogPSAkTWF0Y2hlc1sxXQogICAgJGluZGVrcyA9IFtpbnRdJE1hdGNoZXNbMl0KICAgICR2bWVzbmlrID0gR2V0LU5ldEFkYXB0ZXIgLVBoeXNpY2FsIHwgV2hlcmUtT2JqZWN0IHsgJF8uaWZJbmRleCAtZXEgJGluZGVrcyB9CiAgICBpZiAoJHZtZXNuaWspIHsKICAgICAgICBpZiAoJHVrYXogLWVxICdTRVQnKSB7CiAgICAgICAgICAgIFNldC1EbnNDbGllbnRTZXJ2ZXJBZGRyZXNzIC1JbnRlcmZhY2VJbmRleCAkaW5kZWtzIC1TZXJ2ZXJBZGRyZXNzZXMgJzEyNy4wLjAuMScKICAgICAgICB9IGVsc2UgewogICAgICAgICAgICBTZXQtRG5zQ2xpZW50U2VydmVyQWRkcmVzcyAtSW50ZXJmYWNlSW5kZXggJGluZGVrcyAtUmVzZXRTZXJ2ZXJBZGRyZXNzZXMKICAgICAgICB9CiAgICAgICAgQ2xlYXItRG5zQ2xpZW50Q2FjaGUKICAgIH0KfQo='))
$zahteva = Join-Path $mapa 'zahteva.txt'
Set-Content -LiteralPath $zahteva -Value '' -Encoding ASCII
icacls $zahteva /grant 'Users:M' | Out-Null
$uporabnik = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$dejanje = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -File "' + $skripta + '"')
$nacelo = New-ScheduledTaskPrincipal -UserId $uporabnik -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName 'SafeerScitDns' -Action $dejanje -Principal $nacelo -Force | Out-Null
