# Funciones compartidas por Configurar-Despliegue.ps1 y Desplegar.ps1.
# Hay dos instancias de waitress (8000 y 8001) detras de Caddy. Caddy consulta
# /salud/ de cada una y solo manda peticiones a las que responden 200.

$ErrorActionPreference = 'Stop'
$Proyecto = Split-Path $PSScriptRoot -Parent
$Instancias = @{
    8000 = 'Sistema TI - Waitress'
    8001 = 'Sistema TI - Waitress 8001'
}
$DirMarcas = Join-Path $Proyecto 'despliegue'

function Assert-Administrador {
    $identidad = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $identidad.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Ejecuta este script como administrador (clic derecho > Ejecutar con PowerShell como administrador).'
    }
}

function Write-Paso([string]$Mensaje) {
    $linea = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $Mensaje"
    Write-Host $linea
    $linea | Add-Content (Join-Path $Proyecto 'logs\despliegue.log') -Encoding utf8
}

function Get-EstadoSalud([int]$Puerto) {
    (curl.exe -s -o NUL -m 3 -w '%{http_code}' "http://127.0.0.1:$Puerto/salud/")
}

function Wait-Salud([int]$Puerto, [int]$Segundos = 90) {
    $limite = (Get-Date).AddSeconds($Segundos)
    while ((Get-Date) -lt $limite) {
        if ((Get-EstadoSalud $Puerto) -eq '200') { return }
        Start-Sleep -Milliseconds 500
    }
    throw "La instancia $Puerto no respondio /salud/ en $Segundos s. Revisa logs\waitress*.log. La otra instancia sigue atendiendo."
}

function Get-PidInstancia([int]$Puerto) {
    $conexion = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Puerto -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($conexion) { return $conexion.OwningProcess }
    return $null
}

function Invoke-RecargaCaddy {
    & (Join-Path $Proyecto 'caddy\caddy.exe') reload --config (Join-Path $Proyecto 'caddy\Caddyfile') --adapter caddyfile
    if ($LASTEXITCODE -ne 0) { throw 'Caddy rechazo la configuracion; sigue funcionando con la anterior.' }
}

# Saca una instancia de servicio sin cortar a nadie y la vuelve a levantar con
# el codigo actual: 1) la marca hace que /salud/ responda 503 y Caddy deja de
# mandarle peticiones nuevas; 2) se espera a que termine lo que tenia en curso
# (un PDF puede tardar hasta 90 s); 3) se reinicia y se espera a que este sana.
function Update-Instancia([int]$Puerto, [int]$EsperaVaciado) {
    $pidActual = Get-PidInstancia $Puerto
    if ($pidActual) {
        New-Item -ItemType Directory -Force $DirMarcas | Out-Null
        $marca = Join-Path $DirMarcas "drenar-$pidActual"
        New-Item -ItemType File -Force $marca | Out-Null
        Write-Paso "Instancia $Puerto fuera de servicio; esperando $EsperaVaciado s a que termine lo que tiene en curso."
        Start-Sleep -Seconds $EsperaVaciado
        Stop-Process -Id $pidActual -Force
        Remove-Item $marca -ErrorAction SilentlyContinue
    }
    # Si la tarea sigue marcada como en ejecucion, Windows ignoraria el arranque.
    $limite = (Get-Date).AddSeconds(15)
    while ((Get-ScheduledTask -TaskName $Instancias[$Puerto]).State -eq 'Running' -and (Get-Date) -lt $limite) {
        Start-Sleep -Milliseconds 500
    }
    Start-ScheduledTask -TaskName $Instancias[$Puerto]
    Wait-Salud $Puerto
    Start-Sleep -Seconds 5   # Caddy revisa cada 2 s: que la vea sana antes de seguir
    Write-Paso "Instancia $Puerto en linea con el codigo actual."
}
