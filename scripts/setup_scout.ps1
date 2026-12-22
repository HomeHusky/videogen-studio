# Run with PowerShell 7 from the repository root. Requires uv, Git, Node >=22.19 and FFmpeg.
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true
Set-Location (Join-Path $PSScriptRoot "..")
New-Item -ItemType Directory -Force .tools | Out-Null
$repos = @{
  "JuneYaooo/rea-video" = "80deb2b46c09242aa3bf20fcd2ba65beb84c0345"
  "OpenMontageInc/OpenMontage" = "4daa0566053be270ee6109dee0b0c940bcce7301"
  "darkzOGx/youtube-automation-agent" = "81e0d5474d734f2fca85d297756c4b9db259d3a7"
}
foreach ($repo in $repos.Keys) {
  $dir = Join-Path .tools ($repo.Split('/')[-1])
  if (!(Test-Path $dir)) {
    git init -q $dir
    git -C $dir fetch -q --depth 1 "https://github.com/$repo.git" $repos[$repo]
    git -C $dir checkout -q --detach FETCH_HEAD
  }
  if ((git -C $dir rev-parse HEAD) -ne $repos[$repo]) { throw "Unexpected revision in $dir" }
}
if (!(Test-Path .tools/py/Scripts/python.exe)) { uv venv --python 3.12 .tools/py }
uv pip install --python .tools/py/Scripts/python.exe vieneu==3.9.0 tokenizers==0.22.2 .tools/rea-video
npm install --prefix .tools --no-audit --no-fund hyperframes@0.10.60 gsap@3.15.1 winston@3.19.0 chalk@4.1.2 openai@6.49.0
