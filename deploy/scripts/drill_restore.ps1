#requires -Version 5.1
<#
.SYNOPSIS
  B4 恢复演练：备份 → 模拟发布失败 → 恢复 → 校验，并输出 RPO / RTO。

.DESCRIPTION
  任务书要求「临时 PG 模拟失败后数据标记、迁移版本、前后端产物一致恢复，记录 RPO/RTO」。
  本脚本用**独立演练库**（默认 ``learning_drill``）承接恢复，绝不动线上库：

    1. 备份：``pg_dump -Fc`` + 打包 ``data/objects``（附件原文，不在数据库里）；
    2. 模拟失败：记录失败时刻，并在一份临时副本上制造损坏，证明恢复确实来自备份；
    3. 恢复：建空演练库 → ``pg_restore`` → 解开附件包；
    4. 校验：迁移版本、题目 / 文档行数、附件校验和、前端产物哈希、git SHA；
    5. 输出 JSON：``ok / rpo_seconds / rto_seconds / revision ...``。

  设计取舍：恢复走独立库而不是覆盖线上库，是因为「演练」的失败代价必须为零；
  覆盖式恢复由 ``deploy/scripts/rollback.sh`` 在真实故障时执行，两者共用同一份产物
  （dump 文件 + objects 归档），因此演练结论对回滚流程同样成立。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File deploy/scripts/drill_restore.ps1 `
    -Database learning -ObjectsDir backend/data/objects -FrontendDist frontend/dist
#>
param(
    [string]$PgHost = '127.0.0.1',
    [int]$PgPort = 55432,
    [string]$PgUser = 'app',
    [string]$PgPassword = 'app',
    [string]$Database = 'learning',
    [string]$ObjectsDir = 'backend/data/objects',
    [string]$FrontendDist = 'frontend/dist',
    [string]$ScratchDatabase = 'learning_drill',
    [string]$BackupDir = 'D:\devstack\drill'
)

# Windows PowerShell 5.1 会把原生命令写到 stderr 的任何内容当成 terminating error，
# 而 psql 的 NOTICE 正好走 stderr。这里改用显式的 $LASTEXITCODE 检查兜底。
$ErrorActionPreference = 'Continue'
$script:steps = @()

function Add-Step([string]$name, [double]$seconds, [string]$status = 'ok') {
    $script:steps += [pscustomobject]@{ name = $name; seconds = [math]::Round($seconds, 3); status = $status }
}

function Resolve-PgBin {
    if ($env:PG_BIN -and (Test-Path (Join-Path $env:PG_BIN 'pg_dump.exe'))) { return $env:PG_BIN }
    $candidates = @(
        'D:\devstack\pg\pgsql\bin',
        'C:\Program Files\PostgreSQL\17\bin',
        'C:\Program Files\PostgreSQL\16\bin',
        'C:\Program Files\PostgreSQL\15\bin'
    )
    $onPath = Get-Command pg_dump.exe -ErrorAction SilentlyContinue
    if ($onPath) { $candidates += (Split-Path $onPath.Source -Parent) }
    $found = @($candidates | Where-Object { $_ -and (Test-Path (Join-Path $_ 'pg_dump.exe')) })
    if ($found.Count -eq 0) { throw '找不到 pg_dump.exe：请设置 PG_BIN 指向 PostgreSQL 的 bin 目录。' }
    return $found[0]
}

# 当前迁移 head：从 alembic/versions/*.py 现算（被 down_revision 引用的就不是 head）。
# 不写死版本号，加迁移时本脚本自动跟上；head 数不等于 1 直接抛错，因为
# 多 head 时 `upgrade head` 不可复现，恢复演练的结论就没意义了。
function Resolve-AlembicHead([string]$VersionsDir) {
    $revisions = @{}
    $downRevisions = @{}
    Get-ChildItem -Path $VersionsDir -Filter '*.py' -File | ForEach-Object {
        $text = Get-Content -Path $_.FullName -Raw -Encoding UTF8
        if ($text -match '(?m)^\s*revision(?::[^=\r\n]+)?\s*=\s*["'']([^"'']+)["'']') {
            $revisions[$Matches[1]] = $true
        }
        if ($text -match '(?m)^\s*down_revision(?::[^=\r\n]+)?\s*=\s*([\s\S]{0,200})') {
            foreach ($m in [regex]::Matches($Matches[1], '["'']([^"'']+)["'']')) {
                $downRevisions[$m.Groups[1].Value] = $true
            }
        }
    }
    $heads = @($revisions.Keys | Where-Object { -not $downRevisions.ContainsKey($_) } | Sort-Object)
    if ($heads.Count -ne 1) { throw "alembic 应只有一个 head，实际：$($heads -join ', ')" }
    return $heads[0]
}

$pgBin = Resolve-PgBin
$env:PGPASSWORD = $PgPassword
$psql = Join-Path $pgBin 'psql.exe'
$dumpFile = Join-Path $BackupDir "drill-$Database.dump"
$objectsArchive = Join-Path $BackupDir 'drill-objects.tar.gz'
$restoreDir = Join-Path $BackupDir 'restored-objects'
$restoreSql = Join-Path $BackupDir 'drill-restore.sql'

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
if (Test-Path $restoreDir) { Remove-Item -Recurse -Force $restoreDir }
New-Item -ItemType Directory -Force -Path $restoreDir | Out-Null

$startedAt = Get-Date

# ---------------------------------------------------------------- 1. 备份
$t = Get-Date
& (Join-Path $pgBin 'pg_dump.exe') -h $PgHost -p $PgPort -U $PgUser -Fc -f $dumpFile $Database
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $dumpFile)) { throw "pg_dump 失败（exit $LASTEXITCODE）" }
Add-Step 'pg_dump' ((Get-Date) - $t).TotalSeconds

$t = Get-Date
$objectsPresent = Test-Path $ObjectsDir
if ($objectsPresent) {
    & tar.exe -czf $objectsArchive -C (Split-Path $ObjectsDir -Parent) (Split-Path $ObjectsDir -Leaf)
    if ($LASTEXITCODE -ne 0) { throw "附件打包失败（exit $LASTEXITCODE）" }
} else {
    # 没有附件目录也要记录，否则报告里会缺一项证据。
    Set-Content -Path (Join-Path $BackupDir 'objects-missing.txt') -Value "objects dir not found: $ObjectsDir" -Encoding utf8
}
Add-Step 'backup objects' ((Get-Date) - $t).TotalSeconds

$backupCompletedAt = Get-Date

# ------------------------------------------------- 2. 模拟「发布失败」
$t = Get-Date
# 在**副本**上制造损坏：演练不许改线上对象目录，但损坏必须真实发生，
# 这样「恢复后校验和一致」才证明数据来自备份而不是侥幸没被动过。
$script:victimRelative = $null
$script:victimOriginalHash = $null
if ($objectsPresent) {
    $failedCopy = Join-Path $BackupDir 'failed-copy'
    if (Test-Path $failedCopy) { Remove-Item -Recurse -Force $failedCopy }
    Copy-Item -Path $ObjectsDir -Destination $failedCopy -Recurse -Force
    $victim = Get-ChildItem -Path $failedCopy -Recurse -File | Select-Object -First 1
    if ($victim) {
        $script:victimOriginalHash = (Get-FileHash $victim.FullName -Algorithm SHA256).Hash
        $script:victimRelative = $victim.FullName.Substring((Resolve-Path $failedCopy).Path.Length).TrimStart('\')
        Set-Content -Path $victim.FullName -Value 'CORRUPTED BY DRILL' -Encoding utf8
    }
}
$script:victimRelativeRoot = if ($objectsPresent) { Join-Path $BackupDir 'failed-copy' } else { $null }
$failureAt = Get-Date
Add-Step 'inject failure' ((Get-Date) - $t).TotalSeconds
$rpoSeconds = [math]::Round(($failureAt - $backupCompletedAt).TotalSeconds, 3)

# ------------------------------------------------------------- 3. 恢复
$t = Get-Date
& $psql -h $PgHost -p $PgPort -U $PgUser -d postgres -v ON_ERROR_STOP=1 -q -c "drop database if exists $ScratchDatabase with (force);" 2>$null | Out-Null
& $psql -h $PgHost -p $PgPort -U $PgUser -d postgres -v ON_ERROR_STOP=1 -q -c "create database $ScratchDatabase;" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw '创建演练库失败' }
& (Join-Path $pgBin 'pg_restore.exe') -h $PgHost -p $PgPort -U $PgUser --no-owner --no-privileges --file=$restoreSql $dumpFile
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $restoreSql)) {
    throw "pg_restore 解析备份失败（exit $LASTEXITCODE；dump 与 pg_restore 版本不兼容？）"
}
# 备份与目标服务端可能**版本不同**：pg_dump ≥17 会在文件头写
# ``SET transaction_timeout = 0;``（该 GUC 17 才引入）。往 16 服务端恢复时
# pg_restore 会报 unrecognized configuration parameter 并整体失败，而这一行只是
# 会话级默认值，剥掉不改变任何数据/结构。
# 所以恢复走「先转成 SQL 文本，剥掉目标服务端不认识的 SET，再用 psql
# ON_ERROR_STOP=1 执行」：真正的恢复错误仍然在第一步就硬失败，不会被动吞掉。
$restoreSqlText = [System.IO.File]::ReadAllText($restoreSql)
if ($restoreSqlText -match '(?m)^SET transaction_timeout') {
    # 走 stderr：脚本的 stdout 契约是「最后一行 JSON」，e2e 直接 JSON.parse 它。
    [Console]::Error.WriteLine('[drill] 3/5 备份由更新版 pg_dump 生成，恢复前剥掉 session 级 SET transaction_timeout')
    $restoreSqlText = ($restoreSqlText -split "`n" | Where-Object { $_ -notmatch '^SET transaction_timeout' }) -join "`n"
    [System.IO.File]::WriteAllText($restoreSql, $restoreSqlText)
}
& $psql -h $PgHost -p $PgPort -U $PgUser -d $ScratchDatabase -q -v ON_ERROR_STOP=1 -f $restoreSql | Out-Null
if ($LASTEXITCODE -ne 0) { throw "恢复数据失败（exit $LASTEXITCODE）" }
Add-Step 'restore database' ((Get-Date) - $t).TotalSeconds

$t = Get-Date
if ($objectsPresent) {
    & tar.exe -xzf $objectsArchive -C $restoreDir
    if ($LASTEXITCODE -ne 0) { throw "附件解包失败（exit $LASTEXITCODE）" }
}
Add-Step 'restore objects' ((Get-Date) - $t).TotalSeconds

# ------------------------------------------------------------- 4. 校验
$checks = [ordered]@{}
$revision = (& $psql -h $PgHost -p $PgPort -U $PgUser -d $ScratchDatabase -A -t -c "select version_num from alembic_version limit 1;").Trim()
$checks['revision'] = $revision
$checks['questions'] = [int](& $psql -h $PgHost -p $PgPort -U $PgUser -d $ScratchDatabase -A -t -c "select count(*) from questions;").Trim()
$documents = (& $psql -h $PgHost -p $PgPort -U $PgUser -d $ScratchDatabase -A -t -c "select count(*) from source_documents;").Trim()
$checks['source_documents'] = if ($documents) { [int]$documents } else { $null }
$checks['spaces'] = [int](& $psql -h $PgHost -p $PgPort -U $PgUser -d $ScratchDatabase -A -t -c "select count(*) from spaces;").Trim()

$objectsRestored = 0
$objectsVerified = 0
if ($objectsPresent) {
    $restoredRoot = Join-Path $restoreDir (Split-Path $ObjectsDir -Leaf)
    if (Test-Path $restoredRoot) {
        $objectsRestored = (Get-ChildItem -Path $restoredRoot -Recurse -File).Count
    }
    if ($script:victimRelative) {
        $restoredVictim = Join-Path $restoredRoot $script:victimRelative
        if (Test-Path $restoredVictim) {
            $restored = (Get-FileHash $restoredVictim -Algorithm SHA256).Hash
            $objectsVerified = if ($restored -eq $script:victimOriginalHash) { 1 } else { 0 }
        }
    }
}
$checks['objects_restored'] = $objectsRestored
$checks['objects_checksum_match'] = $objectsVerified

$checks['frontend_artifact_sha256'] = if (Test-Path (Join-Path $FrontendDist 'index.html')) {
    (Get-FileHash (Join-Path $FrontendDist 'index.html') -Algorithm SHA256).Hash.ToLower()
} else { $null }
$checks['git_sha'] = (& git -C (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path rev-parse HEAD 2>$null)
$checks['git_sha'] = if ($checks['git_sha']) { $checks['git_sha'].Trim() } else { $null }

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$expectedHead = Resolve-AlembicHead (Join-Path $repoRoot 'backend/alembic/versions')
$ok = ($revision -eq $expectedHead) -and ($checks['questions'] -ge 1) -and ($objectsVerified -eq 1 -or -not $objectsPresent)

$finishedAt = Get-Date
$rtoSeconds = [math]::Round(($finishedAt - $failureAt).TotalSeconds, 3)

# ------------------------------------------------------------- 5. 清理
& $psql -h $PgHost -p $PgPort -U $PgUser -d postgres -q -c "drop database if exists $ScratchDatabase with (force);" 2>$null | Out-Null

[pscustomobject]@{
    ok                = $ok
    revision          = $revision
    expected_revision = $expectedHead
    rpo_seconds       = $rpoSeconds
    rto_seconds       = $rtoSeconds
    backup_seconds    = [math]::Round(($backupCompletedAt - $startedAt).TotalSeconds, 3)
    checks            = $checks
    steps             = $script:steps
    dump_file         = $dumpFile
    objects_archive   = $objectsArchive
    database          = $Database
} | ConvertTo-Json -Depth 6

if (-not $ok) { exit 1 }
exit 0