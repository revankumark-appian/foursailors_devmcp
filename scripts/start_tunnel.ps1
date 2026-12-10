<#
.SYNOPSIS
  Expose the local orchestrator (port 8000) over public HTTPS so the Appian Release Console can reach it.

.DESCRIPTION
  Three ways, pick one:

    Quick tunnel (default, no account)   .\scripts\start_tunnel.ps1
      Cloudflare gives a random https://<words>.trycloudflare.com URL. It CHANGES every time the tunnel
      starts, so the RC_Orchestrator connected system's base URL must be updated each time.

    Cloudflare named tunnel (fixed URL)  $env:CLOUDFLARE_TUNNEL_TOKEN = '<token>'; .\scripts\start_tunnel.ps1 -Provider cloudflare-named
      Create the tunnel in the Cloudflare dashboard (Zero Trust > Networks > Tunnels), add a public hostname
      on your domain pointing at http://127.0.0.1:8000, and copy the tunnel token. The URL never changes.

    ngrok (fixed free domain)            .\scripts\start_tunnel.ps1 -Provider ngrok -Domain <name>.ngrok-free.app
      One-time: sign up at ngrok.com, claim the free static domain (Domains page), put ngrok.exe in tools\
      and run `tools\ngrok.exe config add-authtoken <token>` yourself (the token stays in ngrok's own config).

  Cloudflare tunnels connect out on TCP/UDP port 7844. Networks that block it (this one does) get HTTP 530
  from the public URL: use ngrok, which connects out on 443.

  Every option terminates TLS at the provider's edge, so the provider can see request headers, including
  X-Webhook-Token. Rotate the token if you stop trusting a provider.

  Before opening anything the script checks that the orchestrator is running and REQUIRES a token
  (GET /healthz must answer 401 without X-Webhook-Token). Set PUBLIC_MODE=true in .env as well, so the
  orchestrator also refuses to start without a token and hides /docs.

  The public URL is written to state/tunnel_url.txt (git-ignored). Stop the tunnel with Ctrl+C.
  Tokens are read from the environment and never printed.
#>
[CmdletBinding()]
param(
    [ValidateSet('cloudflare-quick', 'cloudflare-named', 'ngrok')]
    [string]$Provider = 'cloudflare-quick',
    [string]$Domain,
    [int]$Port = 8000,
    [switch]$SkipAuthCheck
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$stateDir = Join-Path $root 'state'
$urlFile = Join-Path $stateDir 'tunnel_url.txt'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null

function Find-Tool([string]$name) {
    $local = Join-Path $root "tools\$name.exe"
    if (Test-Path $local) { return $local }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

# --- 1. The orchestrator must be up and must require the token. ------------------------------------- #
if (-not $SkipAuthCheck) {
    $code = & curl.exe -s -o NUL -w '%{http_code}' --max-time 5 "http://127.0.0.1:$Port/healthz"
    if ($code -eq '000') {
        throw "Nothing answers on http://127.0.0.1:$Port. Start the orchestrator first."
    }
    if ($code -ne '401') {
        throw ("GET /healthz answered $code without a token, so the orchestrator is OPEN. Set JIRA_WEBHOOK_TOKEN " +
               "(and PUBLIC_MODE=true) in .env and restart it before exposing it.")
    }
    Write-Host "Orchestrator on port $Port requires X-Webhook-Token (401 without it): OK"
}
$envFile = Join-Path $root '.env'
if (-not (Select-String -Path $envFile -Pattern '^\s*PUBLIC_MODE\s*=\s*(true|1|yes)\s*$' -Quiet -ErrorAction SilentlyContinue)) {
    Write-Warning 'PUBLIC_MODE=true is not set in .env: the orchestrator would start without a token if it were removed.'
}

# --- 2. Start the tunnel. ---------------------------------------------------------------------------- #
switch ($Provider) {
    'cloudflare-quick' {
        $exe = Find-Tool 'cloudflared'
        if (-not $exe) { throw 'cloudflared not found. Put cloudflared.exe in tools\ (see README, "Tunnel").' }
        $log = Join-Path $stateDir 'cloudflared.log'
        Remove-Item $log -ErrorAction SilentlyContinue
        if (Test-Path (Join-Path $env:USERPROFILE '.cloudflared\config.yml')) {
            Write-Warning '~\.cloudflared\config.yml exists; Cloudflare quick tunnels refuse to start with it. Rename it, or use -Provider cloudflare-named.'
        }
        $proc = Start-Process -FilePath $exe -PassThru -NoNewWindow -ArgumentList @(
            'tunnel', '--no-autoupdate', '--logfile', "`"$log`"", '--url', "http://127.0.0.1:$Port")
        $url = $null
        for ($i = 0; $i -lt 60 -and -not $url; $i++) {
            Start-Sleep -Seconds 1
            if ($proc.HasExited) { throw "cloudflared exited (code $($proc.ExitCode)); see $log" }
            if (Test-Path $log) {
                $m = Select-String -Path $log -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' | Select-Object -First 1
                if ($m) { $url = $m.Matches[0].Value }
            }
        }
        if (-not $url) { Stop-Process -Id $proc.Id -Force; throw "No tunnel URL after 60 s; see $log" }
        Set-Content -Path $urlFile -Value $url -NoNewline -Encoding ascii
        Write-Host ''
        Write-Host "Public URL: $url" -ForegroundColor Green
        Write-Host "(saved to state\tunnel_url.txt). This URL changes on every start: update the RC_Orchestrator"
        Write-Host 'connected system base URL in Appian. Ctrl+C stops the tunnel.'
        try { Wait-Process -Id $proc.Id } finally { if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force } }
    }
    'cloudflare-named' {
        $exe = Find-Tool 'cloudflared'
        if (-not $exe) { throw 'cloudflared not found. Put cloudflared.exe in tools\ (see README, "Tunnel").' }
        if (-not $env:CLOUDFLARE_TUNNEL_TOKEN) { throw 'Set $env:CLOUDFLARE_TUNNEL_TOKEN to the tunnel token first.' }
        if ($Domain) { Set-Content -Path $urlFile -Value "https://$Domain" -NoNewline -Encoding ascii }
        Write-Host "Starting the named Cloudflare tunnel$(if ($Domain) { " for https://$Domain" }). Ctrl+C stops it."
        # cloudflared reads TUNNEL_TOKEN from the environment, so the token never appears on a command line.
        $env:TUNNEL_TOKEN = $env:CLOUDFLARE_TUNNEL_TOKEN
        try { & $exe tunnel --no-autoupdate run } finally { Remove-Item Env:TUNNEL_TOKEN -ErrorAction SilentlyContinue }
    }
    'ngrok' {
        $exe = Find-Tool 'ngrok'
        if (-not $exe) { throw 'ngrok not found. Install it, then run: ngrok config add-authtoken <token>' }
        $ngrokArgs = @('http', "$Port")
        if ($Domain) {
            $ngrokArgs = @('http', "--domain=$Domain", "$Port")
            Set-Content -Path $urlFile -Value "https://$Domain" -NoNewline -Encoding ascii
        }
        Write-Host "Starting ngrok$(if ($Domain) { " on https://$Domain" }). Ctrl+C stops it."
        & $exe @ngrokArgs
    }
}
