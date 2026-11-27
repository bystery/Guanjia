param(
    [Parameter(Mandatory = $true)][string]$ResultFile,
    [Parameter(Mandatory = $true)][string]$RunId,
    [string]$RequestId,
    [ValidateRange(60, 86400)][int]$HeartbeatSeconds = 7200,
    [switch]$SignalReady
)

$ErrorActionPreference = 'Stop'
$directory = [IO.Path]::GetDirectoryName($ResultFile)
$name = [IO.Path]::GetFileName($ResultFile)

function Write-WatchdogEvent {
    param([string]$Dir, [string]$WatchRunId, [string]$WatchRequestId, [int]$Seconds)
    $record = [ordered]@{
        schema = 'butler-monitor/1'
        type = 'guanjia.watchdog'
        runId = $WatchRunId
        requestId = $WatchRequestId
        firedAt = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
        watchdogSeconds = $Seconds
        acked = $false
    }
    $target = Join-Path $Dir 'watchdog-event.json'
    $tmp = Join-Path $Dir ('.watchdog-event.json.' + [guid]::NewGuid().ToString('N') + '.tmp')
    # PowerShell 5.1 -Encoding utf8 adds a BOM.
    [IO.File]::WriteAllText($tmp, ($record | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $target -Force
}

# 宿主契约不改 guanjia.completed 事件名；payload 顶层用 outcome 强显式标注成败：
# completed 且验收通过=succeeded；completed 但 accepted=false=uncertain（产物
# 验收没过）；deliveryUncertain=true（配额假完成检出）也=uncertain——否则唤醒
# 事件顶层写 succeeded 会和 result_view 的"疑似配额假完成"headline 正面冲突
# ；failed/cancelled/not_sent 原样如实；其余（unknown 等）=uncertain。
function Resolve-GuanjiaOutcome {
    param([object]$State, [object]$Accepted, [object]$DeliveryUncertain)
    if ($DeliveryUncertain -eq $true) { return 'uncertain' }
    switch ($State) {
        'completed' { if ($Accepted -eq $true) { 'succeeded' } else { 'uncertain' } }
        'failed' { 'failed' }
        'cancelled' { 'cancelled' }
        'not_sent' { 'not_sent' }
        default { 'uncertain' }
    }
}

# 派工是异步的：run 目录可能尚未创建。FileSystemWatcher 构造器对不存在的目录
# 直接抛异常，这里先有界等待，超时给结构化事件而不是裸崩溃。
$waited = 0
while (-not [IO.Directory]::Exists($directory) -and $waited -lt 120) {
    Start-Sleep -Milliseconds 500
    $waited += 0.5
}
if (-not [IO.Directory]::Exists($directory)) {
    [ordered]@{ type = 'guanjia.monitor.error'; runId = $RunId; requestId = $RequestId
                error = 'E_WATCH_DIR_MISSING'; resultFile = $ResultFile } |
        ConvertTo-Json -Compress
    exit 1
}

$watcher = [IO.FileSystemWatcher]::new($directory, $name)
$watcher.NotifyFilter = [IO.NotifyFilters]'FileName, LastWrite'
$prefix = "guanjia-$PID-$RunId"
$subscriptions = @('Created', 'Changed', 'Renamed') | ForEach-Object {
    $source = "$prefix-$_"
    Register-ObjectEvent -InputObject $watcher -EventName $_ -SourceIdentifier $source | Out-Null
    $source
}

try {
    $watcher.EnableRaisingEvents = $true
    if ($SignalReady) { Write-Output 'guanjia.monitor.ready' }
    # 单次提醒纪律：同一静默段只提醒一次；结果文件出现真实进展（事件）后
    # 重置静默段。watchdog 只是失联提醒，不代表任务失败，不触发任何取消/重派。
    $watchdogFired = $false
    $lastEventAt = Get-Date
    $receiptFile = Join-Path $directory 'receipt.json'
    # receipt 是 routes.execute 在 chain 之前写的合法终态回执；正常 run 的
    # chain 通常紧随其后。给它 5 秒稳定窗，避免在正常“回执已写、验收/chain
    # 尚未落盘”的间隙提前唤醒；超过稳定窗仍无 chain 才发 partial 完成事件。
    # completed 的 partial 只提醒、不退出（chain/验收可能仍在跑，watcher 必须
    # 继续活着等最终 chain）；failed/cancelled/not_sent 不会再有 chain，才退出。
    # 这是完成检测的稳定窗，不是任务执行期限，不会停止任何执行者。
    $receiptSeenAt = $null
    $receiptNotified = $false
    while ($true) {
        $chain = $null
        if ([IO.File]::Exists($ResultFile)) {
            try {
                $chain = Get-Content -LiteralPath $ResultFile -Encoding utf8 -Raw | ConvertFrom-Json
            } catch {
                $chain = $null
            }
            if ($chain -and ($chain.runId -ceq $RunId -or $chain.order.runId -ceq $RunId) -and
                (-not $RequestId -or $chain.requestId -ceq $RequestId -or $chain.order.requestId -ceq $RequestId)) {
                [ordered]@{ type = 'guanjia.completed'; runId = $RunId; requestId = $RequestId
                            eventId = $chain.notification.eventId
                            dispatchState = $chain.receipt.dispatchState
                            accepted = ($chain.accepted -eq $true)
                            outcome = (Resolve-GuanjiaOutcome -State $chain.receipt.dispatchState -Accepted ($chain.accepted -eq $true) -DeliveryUncertain (($chain.receipt.deliveryUncertain -eq $true) -or ($chain.deliveryUncertain -eq $true)))
                            error = $chain.error } |
                    ConvertTo-Json -Compress
                break
            }
        }

        $receipt = $null
        if ([IO.File]::Exists($receiptFile)) {
            try {
                $receipt = Get-Content -LiteralPath $receiptFile -Encoding utf8 -Raw | ConvertFrom-Json
            } catch {
                $receipt = $null
            }
        }
        $receiptTerminal = $false
        if ($receipt -and ($receipt.runId -ceq $RunId -or $receipt.order.runId -ceq $RunId) -and
            (-not $RequestId -or $receipt.requestId -ceq $RequestId -or $receipt.order.requestId -ceq $RequestId) -and
            ($receipt.dispatchState -in @('completed', 'failed', 'cancelled', 'not_sent'))) {
            $receiptTerminal = $true
        }
        if ($receiptTerminal) {
            if ($null -eq $receiptSeenAt) {
                $receiptSeenAt = Get-Date
            } elseif (((Get-Date) - $receiptSeenAt).TotalSeconds -ge 5) {
                if (-not $receiptNotified) {
                    [ordered]@{ type = 'guanjia.completed'; runId = $RunId; requestId = $RequestId
                                eventId = 'turn-' + $RunId
                                dispatchState = $receipt.dispatchState
                                accepted = ($receipt.accepted -eq $true)
                                outcome = (Resolve-GuanjiaOutcome -State $receipt.dispatchState -Accepted ($receipt.accepted -eq $true) -DeliveryUncertain ($receipt.deliveryUncertain -eq $true))
                                error = $receipt.error
                                partial = $true; source = 'receipt' } |
                        ConvertTo-Json -Compress
                    $receiptNotified = $true
                }
                if ($receipt.dispatchState -ne 'completed') {
                    break
                }
            }
        } else {
            $receiptSeenAt = $null
            $receiptNotified = $false
        }

        $event = Wait-Event -Timeout 1
        if ($event) {
            Remove-Event -EventIdentifier $event.EventIdentifier
            $lastEventAt = Get-Date
            $watchdogFired = $false
        } elseif (-not $watchdogFired -and
                  ((Get-Date) - $lastEventAt).TotalSeconds -ge $HeartbeatSeconds) {
            $watchdogFired = $true
            Write-WatchdogEvent -Dir $directory -WatchRunId $RunId `
                -WatchRequestId $RequestId -Seconds $HeartbeatSeconds
            [ordered]@{ type = 'guanjia.watchdog'; runId = $RunId; requestId = $RequestId } |
                ConvertTo-Json -Compress
        }
    }
} finally {
    foreach ($source in $subscriptions) {
        Unregister-Event -SourceIdentifier $source
        Get-Event -SourceIdentifier $source -ErrorAction SilentlyContinue | Remove-Event
    }
    $watcher.Dispose()
}
