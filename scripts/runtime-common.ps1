#Requires -Version 7.0
# Internal helpers; no executable discovery and no system Python fallback.
function Get-AepRuntimeSpec {
    param([string]$Repo)
    $spec = Get-Content -LiteralPath (Join-Path $Repo 'runtime/python-runtime.json') -Raw | ConvertFrom-Json
    if ($spec.schema -ne 1 -or $spec.directory -notmatch '^python-[0-9.]+-win-amd64$' -or
        $spec.sha256 -notmatch '^[a-f0-9]{64}$' -or $spec.profile -ne 'core-stdlib-only') {
        throw 'Invalid runtime manifest'
    }
    return $spec
}

function Get-AepCapabilityReceiptPath {
    param([string]$Directory)
    return (Join-Path $Directory 'aep-capabilities.json')
}

function Test-AepGeneratedPath {
    # One implementation for both the receipt writer and the verifier.  They
    # drifted once and the symptom was a runtime that failed verification the
    # moment it was installed: the writer recorded a root-level ``__pycache__``
    # file that the verifier had already learned to exclude.
    #
    # ``-like`` treats ``**`` as two ordinary ``*``, so ``**/__pycache__/**``
    # needs a literal slash in front and misses a *top-level* ``__pycache__/``.
    # A pattern that starts with ``**/`` must therefore also be tried with that
    # prefix removed, or the exclusion silently does nothing at the root.
    param([string]$RelativePath, [string[]]$Patterns)
    foreach ($pattern in $Patterns) {
        if ($RelativePath -like $pattern -or $RelativePath -like ($pattern -replace '^\*\*/', '')) {
            return $true
        }
    }
    return $false
}

function Test-AepCapabilityLayer {
    # Verifies the optional third-party layer that makes the portable runtime
    # actually usable (pywinauto, psutil, ...).  The layer lives inside the
    # runtime so a clone carries it, but it is hashed separately from the pinned
    # core inventory: the core must stay byte-identical to the published
    # embeddable archive, while the layer legitimately changes with the
    # dependency set.  Absence of a receipt means "no layer", never "trust it".
    param([string]$Directory)
    $receipt = Get-AepCapabilityReceiptPath $Directory
    if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) { return $false }
    $lib = Join-Path $Directory 'Lib'
    $site = Join-Path $lib 'site-packages'
    if (-not (Test-Path -LiteralPath $site -PathType Container)) { throw 'Capability receipt present but Lib/site-packages is missing' }
    $beside = @(Get-ChildItem -LiteralPath $lib -Force | Where-Object Name -ne 'site-packages')
    if ($beside.Count) { throw 'Unexpected content beside the capability layer' }
    $record = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    if ($record.schema -ne 1 -or -not $record.files) { throw 'Invalid capability receipt' }
    # Generated caches are excluded by *declared* pattern, never silently: a
    # package that writes files at import time (comtypes generates its COM
    # wrappers into ``comtypes/gen``, CPython writes ``__pycache__``) would
    # otherwise make a correct runtime unverifiable the moment it is used.
    # Everything that is not generated still has to match byte for byte.
    $generated = @($record.generated)
    if (-not $generated.Count) { $generated = @('**/__pycache__/**') }
    $recorded = @{}
    foreach ($file in $record.files) {
        if ($file.path -notmatch '^[A-Za-z0-9_./+-]+$' -or $file.sha256 -notmatch '^[a-f0-9]{64}$' -or $recorded.ContainsKey($file.path)) {
            throw 'Invalid capability file inventory'
        }
        $recorded[$file.path] = $file.sha256
    }
    # ``-like`` treats ``**`` as two ordinary ``*``, so ``**/__pycache__/**``
    # needs a literal slash in front and therefore misses a *top-level*
    # ``__pycache__/`` directory.  Measured 2026-12-07: importing pythoncom wrote
    # ``__pycache__/pythoncom.cpython-313.pyc`` at the layer root and the layer
    # was declared invalid.  See Test-AepGeneratedPath for the shared rule.
    $actual = @(Get-ChildItem -LiteralPath $site -Recurse -File -Force | Where-Object {
        $rel = [IO.Path]::GetRelativePath($site, $_.FullName).Replace('\', '/')
        -not (Test-AepGeneratedPath -RelativePath $rel -Patterns $generated)
    })
    foreach ($file in $actual) {
        $rel = [IO.Path]::GetRelativePath($site, $file.FullName).Replace('\', '/')
        if (-not $recorded.ContainsKey($rel)) { throw "Unrecorded capability file: $rel" }
        if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant() -ne $recorded[$rel]) {
            throw "Capability file is missing or changed: $rel"
        }
    }
    if ($actual.Count -ne $recorded.Count) { throw 'Capability receipt lists files that are not on disk' }
    return $true
}

function Update-AepRuntimeReceipt {
    # Rewrites the pinned inventory after a deliberate, declared change to the
    # runtime directory (currently: adding the capability layer path to the
    # ``._pth``).  ``archive_sha256`` is preserved, so provenance still points at
    # the published embeddable archive rather than at whatever is on disk now.
    param([string]$Directory, $Spec)
    $receipt = Join-Path $Directory 'aep-runtime.json'
    if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) { throw 'Runtime receipt missing; install the portable core first' }
    $previous = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    if ($previous.archive_sha256 -ne $Spec.sha256) { throw 'Refusing to rewrite a receipt from a different archive' }
    # The two receipts describe the runtime; they are never part of its inventory,
    # because hashing a file into itself can never be satisfied.
    $excluded = @('aep-runtime.json', 'aep-capabilities.json')
    $inventory = @(Get-ChildItem -LiteralPath $Directory -File -Force | Where-Object { $excluded -notcontains $_.Name } |
        Sort-Object Name | ForEach-Object {
            @{ name = $_.Name; sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant() }
        })
    @{ version = $previous.version; archive_sha256 = $previous.archive_sha256; profile = $previous.profile; files = $inventory } |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $receipt -Encoding utf8NoBOM
    return $inventory.Count
}

function Test-AepRuntimeCore {
    # Verifies the pinned core only.  Callers that are about to rewrite the
    # capability layer use this: a stale layer receipt must not block the repair
    # that would refresh it, but a drifted ``python.exe`` always must.
    param([string]$Directory, $Spec)
    $receipt = Join-Path $Directory 'aep-runtime.json'
    if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) { throw 'Runtime receipt missing; install the portable core first' }
    $record = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    if ($record.archive_sha256 -ne $Spec.sha256 -or $record.version -ne $Spec.version -or $record.files.Count -lt 3) {
        throw 'Runtime receipt does not match pinned manifest'
    }
    $names = @()
    foreach ($file in $record.files) {
        if ($file.name -notmatch '^[a-zA-Z0-9_.-]+$' -or $file.sha256 -notmatch '^[a-f0-9]{64}$' -or $names -contains $file.name) {
            throw 'Invalid runtime file inventory'
        }
        $names += $file.name
        $path = Join-Path $Directory $file.name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $file.sha256) {
            throw "Runtime file is missing or changed: $($file.name)"
        }
    }
    foreach ($required in @('python.exe', $Spec.pth, $Spec.stdlib)) {
        if ($names -notcontains $required) { throw "Missing required runtime inventory: $required" }
    }
    return $names
}

function Test-AepRuntime {
    param([string]$Directory, $Spec, [switch]$IgnoreLayer)
    $names = Test-AepRuntimeCore $Directory $Spec
    # A declared capability layer is the only tolerated extra content, and it is
    # itself hashed file-by-file.  Everything else -- DLLs, Python files,
    # directories, sitecustomize -- stays rejected.
    $allowed = @($names) + @('aep-runtime.json')
    $hasLayer = $false
    if ($IgnoreLayer) {
        # The caller is about to own the layer, so a partial or stale one must not
        # block the repair that would refresh it.  Only its *existence* is
        # tolerated; the pinned core above is still fully verified.
        $hasLayer = (Test-Path -LiteralPath (Join-Path $Directory 'Lib') -PathType Container) -or
                    (Test-Path -LiteralPath (Get-AepCapabilityReceiptPath $Directory) -PathType Leaf)
    } else {
        $hasLayer = Test-AepCapabilityLayer $Directory
    }
    if ($hasLayer) { $allowed += @('Lib', 'aep-capabilities.json') }
    $actual = @(Get-ChildItem -LiteralPath $Directory -Force)
    $unexpected = @($actual | Where-Object { $allowed -notcontains $_.Name })
    if ($unexpected.Count) {
        throw ("Unrecorded runtime content: " + (($unexpected | ForEach-Object Name) -join ', ') + '; inspect before execution')
    }
    $missing = @($names | Where-Object { $actual.Name -notcontains $_ })
    if ($missing.Count) { throw ("Runtime inventory listed but absent: " + ($missing -join ', ')) }
    return $hasLayer
}

