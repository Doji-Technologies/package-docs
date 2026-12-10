# package-docs

Builds the [docfx](https://dotnet.github.io/docfx/) documentation of every Doji package listed in
`packages.txt` and publishes it to the `gh-pages` branch, which GitHub Pages serves as
`docs.doji-tech.com/<package name>/`.

## When documentation is published

- **Once a day**, the workflow clones the latest commit of each package repository and compares the
  `version` in its `package.json` with the published one (`versions.json` in `gh-pages`). Only packages
  with a different version are rebuilt. When nothing changed, the run ends after a few seconds.
- **A push to `master` of this repository or a manual run** of the workflow rebuilds all packages. Use
  a manual run to publish documentation changes without a version bump.
- **A pull request** builds all packages and uploads them as the `docs` artifact. Nothing is published.

Only the folders of the packages that were built are replaced in `gh-pages`. A package that fails to
build keeps its published documentation, and the workflow run is marked as failed.

## How a package is built

`scripts/plan.sh` selects the packages, `scripts/build-docs.sh` builds each of them with the steps
below, and `scripts/publish.sh` copies the results into the site.

1. `scripts/prepare_docfx.py` reads the package's `docs/docfx.json` and `package.json` and writes
   `docs/docfx.generated.json`. The package repository itself is not changed. The generated config adds:
   - **Unity Editor assemblies** as `references` (`UnityEngine.*`, `UnityEditor.*`).
     `scripts/fetch-unity-editor-refs.sh` copies them out of the
     [GameCI](https://game.ci/docs/docker/docker-images) Editor image for the package's Unity version
     (`"unity"` in `package.json`, default `6000.0`). The Editor is not started, so no license is used.
   - **Dependency packages** as `references`. Every registry dependency in `package.json` is downloaded
     (transitively) and its runtime assemblies are compiled to DLLs with `dotnet build`. Precompiled
     DLLs in the packages are referenced directly. A package comes from the first source that has its
     version:
     1. the `scopedRegistries` that the package or one of its dependencies declares, for the names
        in their scopes,
     2. the Unity registry (`packages.unity.com`),
     3. [OpenUPM](https://openupm.com) (`package.openupm.com`),
     4. the repository in `packages.txt` that contains the package: the tag named after the version
        (`1.2.3`, `v1.2.3`, ...), else the last commit whose `package.json` has the version, else the
        head of the branch, with a warning.

     The compile works like Unity's: `.asmref` folders add their scripts to the referenced assembly
     (also in another package), and DLLs with the `RoslynAnalyzer` label run as analyzers and source
     generators, in Unity's scope (the assembly of their folder and the assemblies that reference
     it). Each compiled DLL is cached under a hash of its inputs: sources, asmdef, referenced
     assemblies, analyzers, defines and the script's cache version. A change of any of them compiles
     it again. A failed compile is cached the same way, with its compiler errors, which are shown
     again on every run until an input changes.
   - `AllowUnsafeBlocks` and the Unity scripting defines as `properties`.
   - **Unity's xref maps** as `xref`, so Unity types link to the Scripting Reference
     (`docs.unity3d.com/<version>/Documentation/ScriptReference/`) and to the package documentation
     (`docs.unity3d.com/Packages/<name>@<major.minor>/`). For a dependency from another source, the
     `xrefmap.yml` of the docfx site at its `documentationUrl` is used, if there is one (for example
     `docs.doji-tech.com/<name>/`).
2. `docfx docs/docfx.generated.json`
3. `docs/_site` is copied to `build/<package name>`.

Each step only warns when it cannot do its work. Without references the documentation still builds,
with unresolved Unity types.

Everything that is downloaded or compiled is stored in `.unity-refs/` and cached between workflow
runs. The repositories cloned for step 4 go to `.unity-refs/obj/git/`, which is not cached. Unity's assemblies are never committed and never part of the published site.

## Logo and favicon

`branding/` has the Doji logo and favicon of all packages. `publish.sh` copies it to the site root, so
browsers load it once for every package, and `prepare_docfx.py` points `_appLogoPath` and
`_appFaviconPath` of each package to it. Package repositories need no copy: a local docfx build of a
package shows docfx's default logo.

## Theme

All packages use the docfx modern template with the Doji theme in `templates/doji`: `main.css` styles code
blocks, inline code, tables and images in the light and dark themes, and `main.js` names the language in the
header bar of each code block. `prepare_docfx.py` sets the template list of every package, so a change here
changes all packages.

## Run it locally

Needs bash, Python 3, curl, the .NET SDK and docfx 2.78 or newer. Use a local Unity installation
instead of Docker, and pass a local checkout of the package repository:

```bash
UNITY_EDITOR_MANAGED="C:/Program Files/Unity/Hub/Editor/6000.0.60f1/Editor/Data/Managed"   bash scripts/build-docs.sh ../tools.doji.midas
```

Without arguments, the script clones and builds everything in `packages.txt`. The result is in
`build/<package name>/`. `docfx serve build` shows it as the site does, at
`http://localhost:8080/<package name>/`.

## Add a package

Add a line to `packages.txt`: `<repository url> [branch]`. Without a branch, the default branch of
the repository is used. The site folder is the `name` in the package's `package.json`. Private
repositories must be readable with the `PAT_TOKEN` secret.

`redirects.txt` lists old site folders that redirect to a new one: `<old folder> <new folder>`. Add a
line when a package is renamed. Publishing replaces the old folder, also when it still has the
documentation of the old package name.
