# Starts the local GitHub MCP server over stdio.
# The GitHub token is read from Git Credential Manager at launch time,
# so no secret is stored in OpenCode configuration.
$ErrorActionPreference = 'Stop'

$inputLines = "protocol=https`nhost=github.com`n`n"
$cred = @{}
($inputLines | & git credential fill 2>$null) | ForEach-Object {
    if ($_ -match '^([^=]+)=(.*)$') { $cred[$matches[1]] = $matches[2] }
}

if (-not $cred['password']) {
    [Console]::Error.WriteLine('github-mcp-server: no GitHub credential found in Git Credential Manager')
    exit 1
}

$env:GITHUB_PERSONAL_ACCESS_TOKEN = $cred['password']

& (Join-Path $PSScriptRoot 'github-mcp-server.exe') stdio --toolsets context,repos,issues,pull_requests
exit $LASTEXITCODE
