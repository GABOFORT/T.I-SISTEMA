# Publica los cambios del codigo sin apagar el sistema.
# Uso (como administrador):  powershell -ExecutionPolicy Bypass -File scripts\Desplegar.ps1
# Primero actualiza la instancia de reserva (8001), que no atiende a nadie; si
# el codigo nuevo no arranca, se detiene ahi y la 8000 sigue con el anterior.
# Despues actualiza la 8000. En todo momento queda una instancia atendiendo.
param([int]$EsperaVaciado = 95)

. (Join-Path $PSScriptRoot 'despliegue_comun.ps1')
Assert-Administrador

Write-Paso '--- Despliegue iniciado ---'
foreach ($puerto in @(8001, 8000)) {
    $otra = if ($puerto -eq 8000) { 8001 } else { 8000 }
    if ((Get-EstadoSalud $otra) -ne '200') {
        throw "La instancia $otra no esta sana; no se toca la $puerto para no dejar el sistema sin servicio."
    }
    Update-Instancia $puerto $EsperaVaciado
}
Write-Paso '--- Despliegue terminado: las dos instancias tienen el codigo actual ---'
