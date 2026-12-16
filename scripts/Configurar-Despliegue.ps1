# Se ejecuta UNA sola vez, como administrador, para pasar de una instancia de
# waitress a dos. No apaga el sistema en ningun momento.
#   1. Crea la tarea "Sistema TI - Waitress 8001" copiando la de la 8000
#      (mismo comando, usuario, arranque al encender y reintentos).
#   2. La enciende y espera a que responda /salud/.
#   3. Cambia Caddy para usar las dos con revision de salud.
#   4. Actualiza la 8000 al codigo actual con Desplegar (vaciado ordenado).
# Uso: powershell -ExecutionPolicy Bypass -File scripts\Configurar-Despliegue.ps1
param([int]$EsperaVaciado = 95)

. (Join-Path $PSScriptRoot 'despliegue_comun.ps1')
Assert-Administrador

$tarea8000 = Get-ScheduledTask -TaskName $Instancias[8000]
if (-not (Get-ScheduledTask -TaskName $Instancias[8001] -ErrorAction SilentlyContinue)) {
    $accion = $tarea8000.Actions[0]
    if ($accion.Arguments -notmatch '127\.0\.0\.1:8000') {
        throw "La tarea de la 8000 no tiene el formato esperado; no se crea nada. Argumentos: $($accion.Arguments)"
    }
    $argumentos = $accion.Arguments -replace '127\.0\.0\.1:8000', '127.0.0.1:8001' -replace 'waitress\.log', 'waitress-8001.log'
    $nuevaAccion = New-ScheduledTaskAction -Execute $accion.Execute -Argument $argumentos -WorkingDirectory $accion.WorkingDirectory
    Register-ScheduledTask -TaskName $Instancias[8001] -Action $nuevaAccion -Trigger $tarea8000.Triggers `
        -Principal $tarea8000.Principal -Settings $tarea8000.Settings | Out-Null
    Write-Paso "Tarea '$($Instancias[8001])' creada: $argumentos"
}

if (-not (Get-PidInstancia 8001)) { Start-ScheduledTask -TaskName $Instancias[8001] }
Wait-Salud 8001
Write-Paso 'Instancia 8001 en linea.'

$caddyfile = Join-Path $Proyecto 'caddy\Caddyfile'
$contenido = Get-Content $caddyfile -Raw
$unaInstancia = "reverse_proxy 127.0.0.1:8000 {`r?`n\s*lb_try_duration 10s`r?`n\s*lb_try_interval 250ms`r?`n\s*request_buffers 32MB`r?`n\s*}"
$dosInstancias = @"
reverse_proxy 127.0.0.1:8000 127.0.0.1:8001 {
		lb_policy first
		lb_try_duration 10s
		lb_try_interval 250ms
		request_buffers 32MB
		health_uri /salud/
		health_interval 2s
		health_timeout 2s
	}
"@
if ($contenido -match [regex]::Escape('127.0.0.1:8000 127.0.0.1:8001')) {
    Write-Paso 'Caddy ya usa las dos instancias.'
} elseif ($contenido -match $unaInstancia) {
    Copy-Item $caddyfile "$caddyfile.antes-dos-instancias" -Force
    [IO.File]::WriteAllText($caddyfile, ($contenido -replace $unaInstancia, $dosInstancias))
    try { Invoke-RecargaCaddy } catch { Copy-Item "$caddyfile.antes-dos-instancias" $caddyfile -Force; throw }
    Write-Paso 'Caddy usa las dos instancias con revision de salud.'
} else {
    throw 'El Caddyfile no tiene el bloque esperado; no se cambio nada en Caddy.'
}

Update-Instancia 8000 $EsperaVaciado
Write-Paso '--- Listo: de ahora en adelante los cambios se publican con scripts\Desplegar.ps1 ---'
