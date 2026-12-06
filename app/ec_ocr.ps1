param(
    [Parameter(Mandatory)][string]$PdfPath,
    [Parameter(Mandatory)][string]$PageNumbers
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$storageFileType = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$documentType = [Windows.Data.Pdf.PdfDocument,Windows.Data.Pdf,ContentType=WindowsRuntime]
$renderOptionsType = [Windows.Data.Pdf.PdfPageRenderOptions,Windows.Data.Pdf,ContentType=WindowsRuntime]
$bitmapDecoderType = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$streamType = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$actionType = [Windows.Foundation.IAsyncAction,Windows.Foundation,ContentType=WindowsRuntime]
$engineType = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$resultType = [Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]

$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethodDefinition -and
    $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
$asActionTask = [System.WindowsRuntimeSystemExtensions].GetMethod('AsTask', [type[]]@($actionType))

function Receive-WinRtResult($operation, [type]$type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($operation))
    return $task.GetAwaiter().GetResult()
}

$languages = @($engineType::AvailableRecognizerLanguages)
$english = $languages | Where-Object LanguageTag -EQ 'en-US' | Select-Object -First 1
if (!$english) { $english = $languages | Where-Object { $_.LanguageTag -like 'en-*' } | Select-Object -First 1 }
$primary = if ($english) { $engineType::TryCreateFromLanguage($english) } else { $engineType::TryCreateFromUserProfileLanguages() }
if (!$primary) { throw 'No suitable Windows OCR language is available.' }
$chinese = $languages | Where-Object { $_.LanguageTag -like 'zh-*' } | Select-Object -First 1
$secondary = if ($chinese -and $primary.RecognizerLanguage.LanguageTag -notlike 'zh-*') {
    $engineType::TryCreateFromLanguage($chinese)
}

$file = Receive-WinRtResult ($storageFileType::GetFileFromPathAsync($PdfPath)) $storageFileType
$pdf = Receive-WinRtResult ($documentType::LoadFromFileAsync($file)) $documentType

foreach ($requested in $PageNumbers.Split(',')) {
    $index = [int]$requested
    $page = $null
    $stream = $null
    $bitmap = $null
    $text = ''
    try {
        $page = $pdf.GetPage([uint32]$index)
        $width = [double]$page.Size.Width
        $height = [double]$page.Size.Height
        $scale = [Math]::Min(3, ($engineType::MaxImageDimension - 1) / [Math]::Max($width, $height))
        $options = [Activator]::CreateInstance($renderOptionsType)
        $options.DestinationWidth = [uint32][Math]::Max(1, [Math]::Floor($width * $scale))
        $options.DestinationHeight = [uint32][Math]::Max(1, [Math]::Floor($height * $scale))
        $options.IsIgnoringHighContrast = $true
        $stream = [Activator]::CreateInstance($streamType)
        $operation = $page.RenderToStreamAsync($stream, $options)
        $asActionTask.Invoke($null, @($operation)).GetAwaiter().GetResult()
        $stream.Seek(0)
        $decoder = Receive-WinRtResult ($bitmapDecoderType::CreateAsync($stream)) $bitmapDecoderType
        $bitmap = Receive-WinRtResult ($decoder.GetSoftwareBitmapAsync()) $bitmapType
        $words = Receive-WinRtResult ($primary.RecognizeAsync($bitmap)) $resultType
        $text = ($words.Lines | ForEach-Object Text) -join "`n"
        if ($secondary) {
            try {
                $more = Receive-WinRtResult ($secondary.RecognizeAsync($bitmap)) $resultType
                $lines = $more.Lines | ForEach-Object Text | Where-Object { $_ -match '[\u3400-\u9FFF]' }
                $text = (@($text) + @($lines)) -join "`n"
            } catch {
                # Keep the primary OCR result if the additional recognizer fails.
            }
        }
    } catch {
        # An unreadable page should not discard the other pages in this PDF.
    } finally {
        if ($bitmap) { $bitmap.Dispose() }
        if ($stream) { $stream.Dispose() }
        if ($page) { $page.Dispose() }
    }
    [Console]::WriteLine((ConvertTo-Json -Compress -InputObject @{ index = $index; text = $text }))
}
