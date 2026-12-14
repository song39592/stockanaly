# INTEGRITY: STOCKPOOL_ST_INTERVALS_GENERATOR_V1
<#
从东方财富 datacenter 的 RPT_IPO_ABSTOCK（A 股历史简称序列）展开 ST/*ST 生效区间。
口径：每条 CHANGE_DATE 是「简称生效日」；相邻两类状态切换时，前一段的 end_date =
后一次切换日（**exclusive**），最后仍戴帽的段 end_date 为空字符串。
生成物固定落在 app/st_intervals/，由后端只读；不在后端另建数据库副本。
#>
param(
    [string]$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path,
    [string]$OutFile = '',
    [int]$PageSize = 500,
    [int]$MaxPages = 60
)
$ErrorActionPreference = 'Stop'
if (-not $OutFile) { $OutFile = Join-Path $ProjectDir 'app/st_intervals/st_intervals.json' }

$base = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
$filter = [uri]::EscapeDataString('(SECURITY_TYPE="A股")')
$rows = New-Object System.Collections.Generic.List[object]
for ($p = 1; $p -le $MaxPages; $p++) {
    $url = "$base`?reportName=RPT_IPO_ABSTOCK&columns=ALL&sortColumns=CHANGE_DATE&sortTypes=1&filter=$filter&pageNumber=$p&pageSize=$PageSize&source=WEB&client=WEB"
    $resp = Invoke-RestMethod -Uri $url -TimeoutSec 60
    if ($null -eq $resp.result -or $null -eq $resp.result.data -or $resp.result.data.Count -eq 0) { break }
    foreach ($d in $resp.result.data) { $rows.Add($d) }
    if ($p -ge $resp.result.pages) { break }
}
if ($rows.Count -lt 1000) { throw "历史简称记录只有 $($rows.Count) 条，疑似接口失败，拒绝生成残缺表" }

$byCode = @{}
foreach ($r in $rows) {
    $code = [string]$r.SECURITY_CODE
    $rawDate = [string]$r.CHANGE_DATE
    if ($code -notmatch '^\d{6}$' -or $rawDate.Length -lt 10) { continue }
    $day = $rawDate.Substring(0, 10)
    if ($day -notmatch '^\d{4}-\d{2}-\d{2}$') { continue }
    if (-not $byCode.ContainsKey($code)) { $byCode[$code] = New-Object System.Collections.ArrayList }
    [void]$byCode[$code].Add([pscustomobject]@{ day = $day; name = [string]$r.CHANGE_AFTER_FN })
}

$intervals = New-Object System.Collections.Generic.List[object]
foreach ($code in $byCode.Keys) {
    $seq = @($byCode[$code] | Sort-Object day)
    $curType = ''
    $cur = $null
    $prevName = ''
    foreach ($it in $seq) {
        $nm = $it.name
        $newType = ''
        if ($nm.Contains('*ST')) { $newType = 'star_st' }
        elseif ($nm.Contains('ST')) { $newType = 'st' }
        if ($newType -ne $curType) {
            if ($cur) { $cur.end_date = $it.day; $intervals.Add($cur) }
            $cur = $null
            if ($newType) {
                $cur = [pscustomobject][ordered]@{
                    code        = $code
                    st_type     = $newType
                    name        = $nm
                    name_before = $prevName
                    start_date  = $it.day
                    end_date    = ''
                    source      = 'eastmoney.RPT_IPO_ABSTOCK'
                }
            }
            $curType = $newType
        }
        $prevName = $nm
    }
    if ($cur) { $intervals.Add($cur) }
}
$sorted = @($intervals | Sort-Object code, start_date)
if ($sorted.Count -lt 1000) { throw "展开后只有 $($sorted.Count) 个 ST 区间，疑似解析失败，拒绝生成残缺表" }

$out = [ordered]@{
    integrity      = 'STOCKPOOL_ST_INTERVALS_V1'
    schema_version = 1
    generated_at   = (Get-Date).ToString('yyyy-MM-dd')
    note           = '应用端静态 ST/*ST 生效区间表；后端只读这一份，不另建数据库副本。end_date 为 exclusive（区间 = [start_date, end_date)），空字符串表示仍在生效。'
    sources        = @([ordered]@{
        id   = 'eastmoney.RPT_IPO_ABSTOCK'
        url  = 'https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_IPO_ABSTOCK&columns=ALL'
        note = 'A 股历史简称生效日序列；按简称中是否含 ST / *ST 展开为状态区间。非交易所公告原文，ann_date / reason 不可得。'
    })
    semantics      = [ordered]@{
        end_date = 'exclusive: start_date <= d < end_date；空 = 至今仍生效'
        st_type  = 'st / star_st（*ST 优先）'
    }
    stats          = [ordered]@{
        name_rows        = $rows.Count
        codes_with_st    = @($sorted | Select-Object -ExpandProperty code -Unique).Count
        intervals        = $sorted.Count
        st_intervals     = @($sorted | Where-Object { $_.st_type -eq 'st' }).Count
        star_st_intervals = @($sorted | Where-Object { $_.st_type -eq 'star_st' }).Count
    }
    intervals      = $sorted
}
$dir = Split-Path -Parent $OutFile
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
$utf8Bom = New-Object System.Text.UTF8Encoding $true
[System.IO.File]::WriteAllText($OutFile, ($out | ConvertTo-Json -Depth 8), $utf8Bom)
"OK intervals=$($sorted.Count) codes=$($out.stats.codes_with_st) out=$OutFile"
