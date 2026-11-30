$failed = $false
foreach ($file in $args) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile(
        $file, [ref]$tokens, [ref]$errors
    )
    foreach ($issue in $errors) {
        [Console]::Error.WriteLine("${file}:$($issue.Extent.StartLineNumber): $($issue.Message)")
        $failed = $true
    }
}
exit [int]$failed
