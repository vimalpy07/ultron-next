# Fixed local speech bridge. One JSON message per line. Never evaluate input as code.
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
function Send-Result($result) {
    [Console]::WriteLine(($result | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
}
function New-Engine($culture, $mode) {
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new([Globalization.CultureInfo]::GetCultureInfo($culture))
    try {
        if ($mode -eq "talk") {
            $free = [System.Speech.Recognition.DictationGrammar]::new()
            $engine.LoadGrammar($free)
            if ($culture -like "en-*") {
                # Bias common openings while keeping ordinary dictation available.
                $prefix = [System.Speech.Recognition.Choices]::new()
                $prefix.Add([string[]]@("remind me to","remind me in","focus for","I am studying for"))
                $command = [System.Speech.Recognition.GrammarBuilder]::new()
                $command.Culture = $engine.RecognizerInfo.Culture
                $command.Append($prefix)
                $command.AppendDictation()
                $engine.LoadGrammar([System.Speech.Recognition.Grammar]::new($command))
                $control = [System.Speech.Recognition.GrammarBuilder]::new()
                $control.Culture = $engine.RecognizerInfo.Culture
                $control.Append([System.Speech.Recognition.Choices]::new([string[]]@("stop listening","continue","set a reminder")))
                $engine.LoadGrammar([System.Speech.Recognition.Grammar]::new($control))
            }
        } else {
            $choices = [System.Speech.Recognition.Choices]::new()
            if ($mode -eq "wake") {
                $choices.Add([string[]]@("hey ultron","stop listening"))
            } else {
                $choices.Add([string[]]@("confirm step","cancel plan","stop listening"))
            }
            $builder = [System.Speech.Recognition.GrammarBuilder]::new()
            $builder.Culture = $engine.RecognizerInfo.Culture
            $builder.Append($choices)
            $engine.LoadGrammar([System.Speech.Recognition.Grammar]::new($builder))
        }
        return $engine
    } catch {
        $engine.Dispose()
        throw
    }
}
try {
    Add-Type -AssemblyName System.Speech
    $synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
    $voices = @($synth.GetInstalledVoices() | Where-Object {$_.Enabled} | ForEach-Object {$_.VoiceInfo})
    $recognizers = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers() | ForEach-Object {$_.Culture.Name})
    Send-Result @{recognizers=$recognizers; voices=@($voices | ForEach-Object {$_.Culture.Name})}
    while ($null -ne ($line = [Console]::ReadLine())) {
        $job = $line | ConvertFrom-Json
        if ($job.mode -eq "exit") { break }
        $audio = $null
        $engine = $null
        try {
            if ($job.mode -in @("say","test")) {
                $voice = $voices | Where-Object {$_.Culture.Name -eq $job.culture} | Select-Object -First 1
                if (!$voice) { throw "Voice unavailable" }
                $synth.SelectVoice($voice.Name)
                if ($job.mode -eq "test") {
                    $audio = [IO.MemoryStream]::new()
                    $synth.SetOutputToWaveStream($audio)
                } else {
                    $synth.SetOutputToDefaultAudioDevice()
                }
                $synth.Speak([string]$job.text)
                $synth.SetOutputToNull()
                if (!$audio) { Send-Result @{ok=$true}; continue }
                $audio.Position = 0
                $engine = New-Engine $job.culture $job.grammar
                $engine.SetInputToWaveStream($audio)
            } elseif ($job.mode -in @("wake","talk","approve")) {
                $engine = New-Engine $job.culture $job.mode
                $engine.SetInputToDefaultAudioDevice()
            } else { throw "Invalid operation" }
            $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds([int]$job.wait)
            $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(800)
            $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromMilliseconds(1400)
            $result = $engine.Recognize([TimeSpan]::FromSeconds([int]$job.wait))
            $engine.SetInputToNull()
            Send-Result @{text=[string]$result.Text; confidence=[double]$result.Confidence}
        } finally {
            if ($engine) { $engine.Dispose() }
            if ($audio) { $audio.Dispose() }
        }
    }
} catch {
    Send-Result @{error="Speech device or engine unavailable"}
    exit 1
} finally {
    if ($synth) { $synth.Dispose() }
}
