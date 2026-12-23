# Start the GEO/crawler Celery worker with logs captured to logs/celery_worker.log
# Usage: powershell -ExecutionPolicy Bypass -File scripts/start_celery_worker.ps1
$logDir = "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }
$logFile = Join-Path $logDir "celery_worker.log"

Write-Host "Starting Celery worker (crawler queue) -> $logFile"
celery --app=app.shared.tasks.celery_app worker `
  -Q crawler `
  --pool=solo `
  --hostname='crawl2%h' `
  --loglevel=info `
  --logfile="$logFile" 2>&1 |
  Tee-Object -FilePath $logFile -Append