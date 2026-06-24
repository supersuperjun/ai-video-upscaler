param(
    [Parameter(Position=0)]
    [string]$InputPath = "",
    [string]$ConfigPath = ""
)

$ScriptVersion = "1.0.0"

# ========================== CONFIGURATION ==========================
$ScriptDir      = Split-Path -Parent $MyInvocation.MyCommand.Definition
$FFmpegPath     = Join-Path $ScriptDir "tools\ffmpeg\bin\ffmpeg.exe"
$FFprobePath    = Join-Path $ScriptDir "tools\ffmpeg\bin\ffprobe.exe"
$RealESRGANPath = Join-Path $ScriptDir "tools\realesrgan\realesrgan-ncnn-vulkan.exe"
$ModelsPath     = Join-Path $ScriptDir "tools\realesrgan\models"
$TempRoot       = Join-Path $ScriptDir "temp_frames"

$VideoTypes   = @("*.mp4","*.mkv","*.avi","*.mov","*.webm","*.flv","*.wmv","*.mts","*.m2ts")
$TargetWidth  = 2560
$TargetHeight = 1440
$ScaleFactor  = 2

$UseQSVEnc    = $true
$Encoder      = "hevc_qsv"
$EncoderQuality = 23

$ModelGeneral = "realesrgan-x2plus"
$ModelAnime   = "realesr-animevideov3-x2"

$KeepFrames   = $false
$EnableDeflicker = $true
$DeflickerSize   = 7
# ==================================================================

$LogFile = ""
$StartTime = Get-Date
$StepMarkers = @{}

function Write-Log {
    param([string]$Msg, [string]$Level="INFO")
    $time = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$time][$Level] $Msg"
    Write-Host $line
    if ($LogFile) { Add-Content -Path $LogFile -Value $line }
}

function Write-Error {
    param([string]$Msg)
    Write-Log -Msg $Msg -Level "ERROR"
}

function Test-Command {
    param([string]$Path, [string]$Name)
    if (-not (Test-Path -LiteralPath $Path)) {
        Write-Error "$Name not found at: $Path"
        return $false
    }
    return $true
}

function Get-VideoInfo {
    param([string]$VideoPath)
    $json = & $FFprobePath -v quiet -print_format json -show_format -show_streams $VideoPath
    $info = $json | ConvertFrom-Json
    $videoStream = $info.streams | Where-Object { $_.codec_type -eq "video" } | Select-Object -First 1
    $audioStream = $info.streams | Where-Object { $_.codec_type -eq "audio" } | Select-Object -First 1
    $width = [int]$videoStream.width
    $height = [int]$videoStream.height
    $fps = [double]($videoStream.r_frame_rate -split '/' | ForEach-Object { [double]$_ } | Select-Object -First 1 -Skip 0)
    $duration = [double]$info.format.duration
    $frameCount = [math]::Round($fps * $duration)
    return @{
        Width = $width
        Height = $height
        FPS = $fps
        Duration = $duration
        FrameCount = $frameCount
        HasAudio = $audioStream -ne $null
        Codec = $videoStream.codec_name
    }
}

function Write-StepStart {
    param([string]$Name)
    $StepMarkers[$Name] = Get-Date
    Write-Log -Msg ">>> [$Name] starting..."
}

function Write-StepEnd {
    param([string]$Name)
    $elapsed = (Get-Date) - $StepMarkers[$Name]
    Write-Log -Msg "<<< [$Name] completed in $($elapsed.Minutes)m $($elapsed.Seconds)s"
}

function Invoke-SafeProcess {
    param([string]$Exe, [string]$Arguments, [string]$Name)
    Write-Log -Msg "Running: $Exe $Arguments"
    $pinfo = New-Object System.Diagnostics.ProcessStartInfo
    $pinfo.FileName = $Exe
    $pinfo.Arguments = $Arguments
    $pinfo.UseShellExecute = $false
    $pinfo.CreateNoWindow = $true
    $p = New-Object System.Diagnostics.Process
    $p.StartInfo = $pinfo
    $p.Start() | Out-Null
    $p.WaitForExit()
    if ($p.ExitCode -ne 0) {
        Write-Error "$Name failed (exit code: $($p.ExitCode))"
        return $false
    }
    return $true
}

function Convert-Video {
    param(
        [string]$InputVideo,
        [string]$OutputVideo,
        [string]$ModelName = $ModelGeneral,
        [bool]$Force30FPS = $false
    )

    $videoBase = [System.IO.Path]::GetFileNameWithoutExtension($InputVideo)
    $videoDir  = [System.IO.Path]::GetDirectoryName($InputVideo)
    $workDir   = Join-Path $TempRoot $videoBase
    $inputDir  = Join-Path $workDir "input_frames"
    $outputDir = Join-Path $workDir "output_frames"
    $doneFile  = Join-Path $workDir ".done"

    $stepDone = @{}
    if (Test-Path -LiteralPath $doneFile) {
        Get-Content -Path $doneFile | ForEach-Object { $stepDone[$_.Trim()] = $true }
    }

    Write-Log -Msg "=== Processing: $InputVideo ==="
    Write-Log -Msg "Output -> $OutputVideo"

    # Step 0: Validate input
    if (-not (Test-Path -LiteralPath $InputVideo)) {
        Write-Error "Input file not found: $InputVideo"
        return $false
    }

    # Step 1: Get video info
    $videoInfo = Get-VideoInfo -VideoPath $InputVideo
    Write-Log "Resolution: $($videoInfo.Width)x$($videoInfo.Height), FPS: $($videoInfo.FPS), Frames: $($videoInfo.FrameCount), Audio: $($videoInfo.HasAudio)"

    # Step 2: Create directories
    if (-not (Test-Path -LiteralPath $inputDir))  { New-Item -ItemType Directory -Path $inputDir -Force | Out-Null }
    if (-not (Test-Path -LiteralPath $outputDir)) { New-Item -ItemType Directory -Path $outputDir -Force | Out-Null }

    # Step 3: Extract frames
    if (-not $stepDone.ContainsKey("extract")) {
        Write-StepStart "Frame Extraction"
        if ($Force30FPS) {
            $ffArgs = "-i `"$InputVideo`" -vf fps=30 -q:v 1 `"$inputDir\frame_%06d.png`""
        } else {
            $ffArgs = "-i `"$InputVideo`" -vsync 0 -q:v 1 `"$inputDir\frame_%06d.png`""
        }
        $ok = Invoke-SafeProcess -Exe $FFmpegPath -Arguments $ffArgs -Name "FFmpeg frame extraction"
        if (-not $ok) { return $false }
        $actualFrames = (Get-ChildItem -LiteralPath $inputDir -Filter "*.png").Count
        Write-Log "Extracted: $actualFrames frames"
        if ($actualFrames -eq 0) { Write-Error "No frames extracted"; return $false }
        Add-Content -Path $doneFile -Value "extract"
        Write-StepEnd "Frame Extraction"
    } else {
        Write-Log "Skipping frame extraction (resume)"
    }

    # Step 4: AI upscale
    if (-not $stepDone.ContainsKey("upscale")) {
        Write-StepStart "AI Upscaling"
        Write-Log "Model: $ModelName, Scale: $ScaleFactor"

        $reArgs = "-i `"$inputDir`" -o `"$outputDir`" -s $ScaleFactor -n $ModelName -m `"$ModelsPath`" -f png"
        $ok = Invoke-SafeProcess -Exe $RealESRGANPath -Arguments $reArgs -Name "Real-ESRGAN upscale"
        if (-not $ok) { return $false }

        $upscaledFrames = (Get-ChildItem -LiteralPath $outputDir -Filter "*.png").Count
        Write-Log "Upscaled: $upscaledFrames frames"
        if ($upscaledFrames -eq 0) { Write-Error "No frames upscaled"; return $false }
        Add-Content -Path $doneFile -Value "upscale"
        Write-StepEnd "AI Upscaling"
    } else {
        Write-Log "Skipping AI upscale (resume)"
    }

    # Step 5: Assemble video with audio
    if (-not $stepDone.ContainsKey("assemble")) {
        Write-StepStart "Video Assembly"

        $framerate = if ($Force30FPS) { 30 } else { $videoInfo.FPS }
        $filterStr = ""
        if ($EnableDeflicker) {
            $filterStr = "-vf deflicker=size=$DeflickerSize"
        }

        $ffInput = "-framerate $framerate -i `"$outputDir\frame_%06d.png`""
        $audioInput = ""
        $mapStr = "-map 0:v:0"

        if ($videoInfo.HasAudio) {
            $audioInput = "-i `"$InputVideo`""
            $mapStr = "-map 0:v:0 -map 1:a:0 -c:a copy"
        }

        $encArgs = "$ffInput $audioInput -c:v $Encoder -global_quality $EncoderQuality -pix_fmt nv12 $filterStr $mapStr -y `"$OutputVideo`""

        $ok = Invoke-SafeProcess -Exe $FFmpegPath -Arguments $encArgs -Name "FFmpeg video assembly"
        if (-not $ok) { return $false }
        Add-Content -Path $doneFile -Value "assemble"
        Write-StepEnd "Video Assembly"
    } else {
        Write-Log "Skipping video assembly (resume)"
    }

    # Step 6: Cleanup temp frames
    if (-not $KeepFrames) {
        Write-Log "Cleaning temporary frame files..."
        Remove-Item -LiteralPath $workDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Log "Cleanup done"
    }

    # Step 7: Verify output
    if (Test-Path -LiteralPath $OutputVideo) {
        $outInfo = Get-VideoInfo -VideoPath $OutputVideo
        Write-Log "Output verified: $($outInfo.Width)x$($outInfo.Height), $($outInfo.FPS)fps"
    }

    $totalTime = (Get-Date) - $StartTime
    Write-Log "=== Completed: $InputVideo (total: $($totalTime.Minutes)m $($totalTime.Seconds)s) ==="
    return $true
}

function Process-SingleVideo {
    param([string]$VideoPath)
    $resolvedPath = Resolve-Path -LiteralPath $VideoPath -ErrorAction SilentlyContinue
    if (-not $resolvedPath) {
        Write-Error "Cannot resolve path: $VideoPath"; return
    }
    $fullPath = $resolvedPath.Path
    $dir = [System.IO.Path]::GetDirectoryName($fullPath)
    $base = [System.IO.Path]::GetFileNameWithoutExtension($fullPath)
    $outFile = Join-Path $dir "${base}_2k.mp4"
    Convert-Video -InputVideo $fullPath -OutputVideo $outFile
}

function Process-Batch {
    param([string]$FolderPath)
    $resolvedPath = Resolve-Path -LiteralPath $FolderPath -ErrorAction SilentlyContinue
    if (-not $resolvedPath) {
        Write-Error "Cannot resolve folder: $FolderPath"; return
    }
    $folder = $resolvedPath.Path
    if (-not (Test-Path -LiteralPath $folder -PathType Container)) {
        Write-Error "Not a directory: $folder"; return
    }

    $videos = @()
    foreach ($ext in $VideoTypes) {
        $videos += Get-ChildItem -LiteralPath $folder -Filter $ext
    }
    $videos = $videos | Sort-Object Name

    if ($videos.Count -eq 0) {
        Write-Log "No video files found in: $folder"
        return
    }

    Write-Log "Found $($videos.Count) videos to process in: $folder"
    $successCount = 0; $failCount = 0

    foreach ($vid in $videos) {
        $outFile = Join-Path $folder "$([System.IO.Path]::GetFileNameWithoutExtension($vid.Name))_2k.mp4"
        $ok = Convert-Video -InputVideo $vid.FullName -OutputVideo $outFile
        if ($ok) { $successCount++ } else { $failCount++ }
    }

    Write-Log "Batch done. Success: $successCount, Failed: $failCount"
}

function Show-Help {
    Write-Host @"
=== up2k.ps1 v$ScriptVersion - 720P to 2K AI Video Upscaler ===

Usage:
  .\up2k.ps1 <video-file-or-folder>
  .\up2k.ps1 C:\videos\myvideo.mp4
  .\up2k.ps1 C:\videos\batch_folder

Options:
  -InputPath    Path to video file or folder (also first positional param)
  -ConfigPath   Path to config JSON file (optional)

Configuration:
  Edit top section of this script to customize:
    FFmpegPath, RealESRGANPath, Encoder settings, Models, etc.

Required tools (auto-detected):
  FFmpeg 8.1.1+ with QSV support  -> D:\vides\tools\ffmpeg\bin\
  Real-ESRGAN-ncnn-vulkan v0.2.0+ -> D:\vides\tools\realesrgan\
"@
}

# ========================== MAIN ==========================
Clear-Host
Write-Host "=== up2k.psn v$ScriptVersion - 720P to 2K Upscaler ===" -ForegroundColor Cyan
Write-Host ""

if (-not (Test-Command -Path $FFmpegPath -Name "FFmpeg")) { exit 1 }
if (-not (Test-Command -Path $RealESRGANPath -Name "Real-ESRGAN")) { exit 1 }

$LogFile = Join-Path $TempRoot "up2k_$(Get-Date -Format 'yyyyMMdd_HHmmss').log"
New-Item -ItemType Directory -Path $TempRoot -Force | Out-Null

if ($InputPath) {
    if (Test-Path -LiteralPath $InputPath -PathType Container) {
        Process-Batch -FolderPath $InputPath
    } elseif (Test-Path -LiteralPath $InputPath -PathType Leaf) {
        Process-SingleVideo -VideoPath $InputPath
    } else {
        Write-Error "Path not found: $InputPath"
        Show-Help
    }
} else {
    Show-Help
}

Write-Host ""
Write-Host "Log saved to: $LogFile"
