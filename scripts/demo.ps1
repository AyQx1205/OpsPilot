# OpsPilot 端到端演示脚本（Windows PowerShell）
#
# 前置：
#   1. docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis
#   2. 起 API（8000）、MCP（8001）；TASK_TRIGGER=celery 时还需 worker/beat
#   3. python -m alembic upgrade head; python scripts/seed_demo.py; python scripts/ingest_kb.py
#
# 用法：
#   powershell -File scripts\demo.ps1
#   powershell -File scripts\demo.ps1 -BaseUrl http://127.0.0.1:8000 -SkipDeploy
#
# 说明：
#   - 三条业务分别是「资源申请」「权限申请」「部署变更」，各自走 提交 → 审批 → 执行 → 结果。
#   - 部署变更受变更窗口约束（工作日 10:00-18:00、每月最后一个工作日冻结）。
#     窗口外会被策略拒绝，这是预期行为，脚本会打印拒绝原因并继续。
#   - 重复演示会累计占用 proj-a 的配额，配额耗尽时请 docker compose down -v 重建数据。

param(
    [string]$BaseUrl = "http://127.0.0.1:8000",
    # 不再提供弱默认值：默认取环境变量 ADMIN_TOKEN，未设置时脚本直接报错
    [string]$AdminToken = $env:ADMIN_TOKEN,
    [int]$TimeoutSeconds = 90,
    [switch]$SkipDeploy
)

$ErrorActionPreference = "Stop"
if ([string]::IsNullOrWhiteSpace($AdminToken)) {
    throw "缺少管理员令牌：请设置环境变量 ADMIN_TOKEN 或传入 -AdminToken（不使用弱默认值）"
}
$Api = "$BaseUrl/api/v1"

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "==== $Text ====" -ForegroundColor Cyan
}

function Read-ResponseText($Response) {
    # Windows PowerShell 5 默认按 ISO-8859-1 解码响应体，这里显式按 UTF-8 还原中文
    $bytes = $Response.RawContentStream.ToArray()
    return [System.Text.Encoding]::UTF8.GetString($bytes)
}

function Invoke-Api {
    param(
        [string]$Method,
        [string]$Path,
        $Body = $null,
        [int]$UserId = 0,
        [hashtable]$ExtraHeaders = @{}
    )
    $headers = @{}
    if ($UserId -gt 0) { $headers["X-User-Id"] = "$UserId" }
    foreach ($key in $ExtraHeaders.Keys) { $headers[$key] = $ExtraHeaders[$key] }

    $params = @{
        Method         = $Method
        Uri            = "$Api$Path"
        Headers        = $headers
        UseBasicParsing = $true
    }
    if ($null -ne $Body) {
        $json = $Body | ConvertTo-Json -Depth 8 -Compress
        $params["ContentType"] = "application/json; charset=utf-8"
        $params["Body"] = [System.Text.Encoding]::UTF8.GetBytes($json)
    }
    $response = Invoke-WebRequest @params
    $text = Read-ResponseText $response
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    return $text | ConvertFrom-Json
}

function Wait-Task {
    param([string]$TaskId, [int]$UserId, [string[]]$Targets)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $task = Invoke-Api -Method GET -Path "/tasks/$TaskId" -UserId $UserId
        if ($Targets -contains $task.status) { return $task }
        Start-Sleep -Milliseconds 800
    }
    throw "任务 $TaskId 在 $TimeoutSeconds 秒内未到达状态 $($Targets -join '/')"
}

function Show-Task($Task) {
    Write-Host ("状态：{0}  意图：{1}" -f $Task.status, $Task.intent)
    if ($Task.result -and $Task.result.final_answer) {
        Write-Host $Task.result.final_answer
    }
    if ($Task.error_code) {
        Write-Host ("错误：{0} · {1}" -f $Task.error_code, $Task.error_message) -ForegroundColor Yellow
    }
}

function Invoke-BusinessFlow {
    param(
        [string]$Title,
        [int]$UserId,
        [int]$ProjectId,
        [string]$InputText,
        [int]$ApproverId
    )
    Write-Step $Title
    $created = Invoke-Api -Method POST -Path "/tasks" -UserId $UserId -Body @{
        input_text = $InputText
        project_id = $ProjectId
    }
    Write-Host "任务：$($created.id)"

    $task = Wait-Task -TaskId $created.id -UserId $UserId -Targets @("waiting_approval", "waiting_input", "succeeded", "failed")
    if ($task.status -eq "failed") {
        Show-Task $task
        return $task
    }
    if ($task.status -eq "waiting_input") {
        Write-Host "需要补充参数：$($task.pending.question)" -ForegroundColor Yellow
        Show-Task $task
        return $task
    }

    $approvalId = $task.pending.approval_ids[0]
    Write-Host ("待审批：approval={0} 单号={1} 风险={2}" -f $approvalId, ($task.pending.request_nos -join ','), $task.pending.risk_level)

    $decision = Invoke-Api -Method POST -Path "/approvals/$approvalId/approve" -UserId $ApproverId -Body @{
        comment = "demo: 已核对规范"
    }
    Write-Host ("审批：{0}（resumed={1}）" -f $decision.status, $decision.resumed)

    $final = Wait-Task -TaskId $created.id -UserId $UserId -Targets @("succeeded", "failed")
    Show-Task $final
    return $final
}

Write-Step "健康检查"
$health = Invoke-WebRequest -Uri "$BaseUrl/healthz" -UseBasicParsing
Write-Host (Read-ResponseText $health)
$ready = Invoke-Api -Method GET -Path "/meta"
Write-Host ("版本 {0} / 环境 {1} / LLM {2}" -f $ready.version, $ready.env, $ready.llm_mode)

Write-Step "准备演示数据"
$seed = Invoke-Api -Method POST -Path "/admin/seed" -ExtraHeaders @{ "X-Admin-Token" = $AdminToken }
Write-Host ("种子数据新增：{0}" -f (($seed.created | ConvertTo-Json -Compress)))

$results = @()

# 业务一：资源申请（bob 在 proj-a 申请 2 核 4G，alice 审批）
$results += Invoke-BusinessFlow -Title "业务一：测试环境资源申请" -UserId 2 -ProjectId 1 `
    -InputText "帮我给项目 A 申请一台 2 核 4G 的测试服务器" -ApproverId 1

# 业务二：权限申请（alice 在 proj-b 给 erin 开部署权限，bob 审批）
$results += Invoke-BusinessFlow -Title "业务二：项目权限申请" -UserId 1 -ProjectId 2 `
    -InputText "给 erin 开通项目 B 的部署权限，只到月底" -ApproverId 2

# 业务三：部署变更（bob 在 proj-b 部署 order-service，alice 审批）
if (-not $SkipDeploy) {
    $results += Invoke-BusinessFlow -Title "业务三：部署变更申请" -UserId 2 -ProjectId 2 `
        -InputText "把项目 B 的 order-service 部署到 staging，版本 v1.4.2" -ApproverId 1
}
else {
    Write-Step "业务三：部署变更申请（已跳过）"
}

Write-Step "结果汇总"
$index = 1
foreach ($item in $results) {
    Write-Host ("{0}. {1}  {2}" -f $index, $item.status, ($item.result.request_nos -join ','))
    $index++
}

$failed = @($results | Where-Object { $_.status -eq "failed" -and $_.error_code -ne "OUT_OF_CHANGE_WINDOW" })
if ($failed.Count -gt 0) {
    Write-Host "存在失败任务，请查看上面的错误信息。" -ForegroundColor Yellow
    exit 1
}
Write-Host "演示完成。" -ForegroundColor Green
