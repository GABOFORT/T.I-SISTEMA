# Respaldo diario de la base del Sistema T.I (incluye fotos, imagenes y firmas).
# Lo ejecuta la tarea programada "Sistema TI - Respaldo BD". La conexion se lee
# del .env del proyecto: este script no guarda ninguna contrasena.
# Restaurar: pg_restore -h localhost -U postgres -d <base_vacia> <archivo>.backup
param(
    [Parameter(Mandatory)][string]$Destino,
    [string]$Proyecto,
    [int]$DiasConservar = 30
)
$ErrorActionPreference = 'Stop'
if (-not $Proyecto) { $Proyecto = Split-Path $PSScriptRoot -Parent }

function Read-EnvValue([string]$Nombre, [string]$PorDefecto = '') {
    $linea = Get-Content (Join-Path $Proyecto '.env') | Where-Object { $_ -match "^$Nombre=" } | Select-Object -First 1
    if ($linea) { return ($linea -replace "^$Nombre=", '').Trim() }
    return $PorDefecto
}

function Write-Bitacora([string]$Mensaje) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $Mensaje" | Add-Content (Join-Path $Destino 'respaldos.log') -Encoding utf8
}

New-Item -ItemType Directory -Force $Destino | Out-Null
$bin = Get-ChildItem 'C:\Program Files\PostgreSQL\*\bin\pg_dump.exe' | Sort-Object FullName -Descending | Select-Object -First 1
$pgRestore = Join-Path $bin.DirectoryName 'pg_restore.exe'

$base = Read-EnvValue 'DB_NAME'
$env:PGPASSWORD = Read-EnvValue 'DB_PASSWORD'
$conexion = @('-h', (Read-EnvValue 'DB_HOST' 'localhost'), '-p', (Read-EnvValue 'DB_PORT' '5432'), '-U', (Read-EnvValue 'DB_USER' 'postgres'))

$archivo = Join-Path $Destino "$base`_$(Get-Date -Format 'yyyy-MM-dd_HHmm').backup"
$temporal = "$archivo.tmp"
try {
    & $bin.FullName @conexion -Fc -f $temporal $base
    if ($LASTEXITCODE -ne 0) { throw "pg_dump termino con codigo $LASTEXITCODE" }
    & $pgRestore --list $temporal | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'el archivo generado no se puede leer con pg_restore' }
    Move-Item $temporal $archivo
    Write-Bitacora "OK     $(Split-Path $archivo -Leaf)  $([math]::Round((Get-Item $archivo).Length / 1MB, 2)) MB"

    Get-ChildItem $Destino -Filter '*.backup' |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$DiasConservar) } |
        ForEach-Object { Remove-Item $_.FullName; Write-Bitacora "BORRA  $($_.Name) (mas de $DiasConservar dias)" }
}
catch {
    Remove-Item $temporal -ErrorAction SilentlyContinue
    Write-Bitacora "ERROR  $($_.Exception.Message)"
    exit 1
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
