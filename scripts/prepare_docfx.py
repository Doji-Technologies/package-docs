#!/usr/bin/env python3
"""Prepare a package repository for a docfx build that resolves Unity types.

Reads <repo>/docs/docfx.json and writes <repo>/docs/docfx.generated.json with:
  * "references": Unity Editor assemblies, precompiled package DLLs, and
    reference DLLs compiled from the package's UPM dependencies
  * "properties": AllowUnsafeBlocks and Unity scripting defines
  * "exclude": Tests/ and Samples~/, which are not API
  * build "xref": Unity's xref maps, rewritten to absolute docs.unity3d.com URLs
  * "_appLogoPath" and "_appFaviconPath": the Doji logo and favicon in branding/ at the site root
  * build "template": the docfx modern template with the Doji theme in templates/doji

Dependencies come from the scoped registries the packages declare, the Unity
registry, OpenUPM, and as a last fallback from the repositories in packages.txt.

Nothing in the package repository is modified. Everything that is downloaded or
compiled goes to the refs directory (default: <package-docs>/.unity-refs), which
is safe to cache between runs.

Every step degrades to a warning: without Editor assemblies, network access or
the .NET SDK, the generated config still builds, just with unresolved types.

Usage:
  prepare_docfx.py <repo>                  print the path of the generated config
  prepare_docfx.py <repo> --print-unity    print the Unity version (major.minor)
  prepare_docfx.py <repo> --print-name     print the package name
  prepare_docfx.py <repo> --print-version  print the package version
"""

import argparse
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

# npm-style registries, in the order they are asked for a package (after its scoped registries).
REGISTRIES = ["https://packages.unity.com", "https://package.openupm.com"]
# Records where a downloaded package came from, in its folder below <refs>/packages.
SOURCE_FILE = ".package-docs-source.json"
# Part of the key of every compiled dependency DLL: change it when the compile changes.
COMPILE_CACHE_VERSION = "2"
# Packages unpacked by an older version (other files kept) are fetched again.
UNPACK_VERSION = 2
DOCS = "https://docs.unity3d.com"
DEFAULT_UNITY = "6000.0"
# Files of a package that are not its API: excluded from every metadata source.
NON_API = ["Tests/**", "**/Tests/**", "Samples~/**"]

# Dependencies that are never part of a package's public API.
SKIP_PACKAGES = re.compile(
    r"^com\.unity\.(modules\..*|test-framework.*|ext\.nunit|nuget\.mono-cecil|ide\..*)$")
# Assemblies inside a dependency that are not needed to resolve its public API.
SKIP_ASSEMBLY = re.compile(r"(Tests?(\.|$)|CodeGen|DocCodeSamples|Benchmarks?)", re.I)
# Unity ignores folders ending in "~" and starting with "."; tests never matter here.
SKIP_DIR = re.compile(r"(^\.|~$|Tests?(\.|$)|^Samples$)", re.I)

# (major, last minor) of every Unity release stream, for UNITY_x_y_OR_NEWER.
UNITY_STREAMS = [(5, 6), (2017, 4), (2018, 4), (2019, 4), (2020, 3), (2021, 3), (2022, 3), (2023, 2)]
BASE_DEFINES = [
    "UNITY_EDITOR", "UNITY_EDITOR_64", "UNITY_STANDALONE", "UNITY_64", "UNITY_ASSERTIONS",
    "ENABLE_UNITY_COLLECTIONS_CHECKS", "NET_STANDARD", "NET_STANDARD_2_0", "NET_STANDARD_2_1",
    "CSHARP_7_3_OR_NEWER",
]


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def info(message):
    print(message, file=sys.stderr)


# --------------------------------------------------------------------------- json

def load_json(path):
    """Loads JSON the way docfx (Newtonsoft) does: comments and trailing commas are fine."""
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            i = text.find("\n", i) if "\n" in text[i:] else n
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 2
        elif c == ",":
            j = i + 1
            while j < n and text[j].isspace():
                j += 1
            if j < n and text[j] in "}]":
                i += 1  # trailing comma
            else:
                out.append(c)
                i += 1
        else:
            out.append(c)
            i += 1
    return json.loads("".join(out))


# ------------------------------------------------------------------------ versions

def version_tuple(version):
    return tuple(int(x) for x in re.findall(r"\d+", version.split("-")[0])[:3])


def major_minor(version):
    return ".".join(version.split(".")[:2])


def unity_defines(unity):
    major, minor = (int(x) for x in unity.split(".")[:2])
    streams = UNITY_STREAMS + [(6000, 99)]
    defines = []
    for stream_major, last_minor in streams:
        first_minor = 3 if stream_major == 5 else 0 if stream_major >= 6000 else 1
        for m in range(first_minor, last_minor + 1):
            if (stream_major, m) <= (major, minor):
                defines.append(f"UNITY_{stream_major}_{m}_OR_NEWER")
    defines += [f"UNITY_{major}", f"UNITY_{major}_{minor}"]
    return defines


def version_defines(asmdef, unity, packages):
    """Evaluates asmdef versionDefines. Only plain 'x.y.z' (= at least) expressions."""
    defines = []
    for entry in asmdef.get("versionDefines") or []:
        name, expression = entry.get("name", ""), entry.get("expression", "")
        have = f"{unity}.999" if name == "Unity" else packages.get(name)
        if not have or not entry.get("define"):
            continue
        if not expression or (re.match(r"^\d[\w.\-]*$", expression)
                              and version_tuple(have) >= version_tuple(expression)):
            defines.append(entry["define"])
    return defines


# ------------------------------------------------------------------------ assemblies

def is_managed_dll(path):
    """True if the file is a PE image with a CLI header (a .NET assembly)."""
    try:
        with open(path, "rb") as f:
            data = f.read(4096)
        pe = int.from_bytes(data[0x3C:0x40], "little")
        if data[:2] != b"MZ" or data[pe:pe + 4] != b"PE\0\0":
            return False
        optional = pe + 24
        magic = int.from_bytes(data[optional:optional + 2], "little")
        directories = optional + (112 if magic == 0x20B else 96)
        clr = directories + 14 * 8
        return int.from_bytes(data[clr:clr + 4], "little") != 0
    except (OSError, IndexError):
        return False


def walk(root):
    """Yields files below root, skipping folders Unity ignores and test folders."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not SKIP_DIR.search(d))
        for name in sorted(files):
            yield os.path.join(folder, name)


def is_analyzer(path):
    """True if the DLL's .meta has the RoslynAnalyzer label: Unity runs it as an analyzer or
    source generator, it is never referenced."""
    try:
        with open(path + ".meta", encoding="utf-8", errors="replace") as f:
            return re.search(r"^-\s*RoslynAnalyzer\s*$", f.read(), re.M) is not None
    except OSError:
        return False


def analyzer_dlls(root):
    return [p for p in walk(root) if p.lower().endswith(".dll") and is_analyzer(p) and is_managed_dll(p)]


def precompiled_dlls(root):
    """Managed plugin DLLs of a package, one per file name (shallowest path wins)."""
    found = {}
    for path in walk(root):
        if (path.lower().endswith(".dll") and os.path.exists(path + ".meta") and is_managed_dll(path)
                and not is_analyzer(path)):
            name = os.path.basename(path).lower()
            if name not in found or path.count(os.sep) < found[name].count(os.sep):
                found[name] = path
    return sorted(found.values())


def editor_references(editor_dir):
    """Unity Editor assemblies: the module assemblies plus the UnityEngine/UnityEditor facades."""
    if not editor_dir or not os.path.isdir(editor_dir):
        return []
    modules = os.path.join(editor_dir, "UnityEngine")
    folder = modules if os.path.isdir(modules) else editor_dir
    return sorted(p for p in glob.glob(os.path.join(folder, "*.dll")) if is_managed_dll(p))


# -------------------------------------------------------------------------- packages

def open_url(url):
    """Returns (stream, close). Uses curl when present: it follows the system certificate store."""
    curl = shutil.which("curl")
    if curl:
        process = subprocess.Popen([curl, "-fsSL", "--retry", "3", url],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def close():
            while process.stdout.read(1 << 16):
                pass
            process.stdout.close()
            error = process.stderr.read().decode(errors="replace").strip()
            if process.wait() != 0:
                raise OSError(error or f"curl exit code {process.returncode}")
        return process.stdout, close
    request = urllib.request.Request(url, headers={"User-Agent": "doji-package-docs"})
    response = urllib.request.urlopen(request, timeout=120)
    return response, response.close


def download(url):
    stream, close = open_url(url)
    data = stream.read()
    close()
    return data


def unpack_package(tar, dest, strip):
    """Unpacks the files of a package archive that matter for compiling it.
    strip: number of leading path parts to drop (1 for the "package/" folder of npm tarballs)."""
    for member in tar:
        parts = [p for p in member.name.split("/") if p not in ("", ".")][strip:]
        if not member.isfile() or not parts or ".." in parts:
            continue
        if any(SKIP_DIR.search(p) for p in parts[:-1]):
            continue
        if not parts[-1].lower().endswith((".cs", ".dll", ".json", ".asmdef", ".asmref", ".dll.meta", ".asmdef.meta", ".asmref.meta")):
            continue
        target = os.path.join(dest, *parts)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as out:
            shutil.copyfileobj(tar.extractfile(member), out)


def install_package(dest, source, unpack):
    """Unpacks into dest via a temporary folder and records where the package came from."""
    tmp = dest + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        unpack(tmp)
        if not os.path.exists(os.path.join(tmp, "package.json")):
            raise OSError("the archive has no package.json")
        with open(os.path.join(tmp, SOURCE_FILE), "w", encoding="utf-8") as f:
            json.dump(dict(source, unpack=UNPACK_VERSION), f, indent=2)
    except (tarfile.TarError, OSError) as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return str(e)
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(tmp, dest)
    return None


def is_installed(folder):
    """True if the folder has the package, unpacked by the current unpack_package."""
    return (os.path.exists(os.path.join(folder, "package.json"))
            and package_source(folder).get("unpack") == UNPACK_VERSION)


def package_source(folder):
    try:
        with open(os.path.join(folder, SOURCE_FILE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Registries:
    """npm-style package registries: the scoped registries that the packages declare (for the
    names in their scopes), then the Unity registry, then OpenUPM."""

    def __init__(self):
        self.scoped = []  # (url, scopes)

    def add_scoped(self, manifest):
        for entry in manifest.get("scopedRegistries") or []:
            url = (entry.get("url") or "").rstrip("/")
            scopes = [s for s in entry.get("scopes") or [] if isinstance(s, str)]
            if url and scopes and (url, scopes) not in self.scoped:
                self.scoped.append((url, scopes))

    def for_package(self, name):
        def in_scope(scope):
            return name == scope or name.startswith(scope + ".")
        urls = [url for url, scopes in self.scoped if any(in_scope(s) for s in scopes)]
        return list(dict.fromkeys(urls + REGISTRIES))

    @staticmethod
    def fetch(registry, name, version, dest):
        """Downloads name@version from one registry. Returns None on success, else the reason."""
        try:
            metadata = json.loads(download(f"{registry}/{name}"))
        except (urllib.error.URLError, OSError, ValueError):
            return "not found"
        entry = (metadata.get("versions") or {}).get(version) if isinstance(metadata, dict) else None
        tarball = ((entry or {}).get("dist") or {}).get("tarball")
        if not tarball:
            return f"no version {version}"
        try:
            data = download(tarball)
        except (urllib.error.URLError, OSError) as e:
            return f"download failed ({e})"
        if data[:2] != b"\x1f\x8b":
            return "the response is not a tarball"

        def unpack(tmp):
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                unpack_package(tar, tmp, 1)
        return install_package(dest, {"registry": registry, "tarball": tarball}, unpack)


def git(folder, *args, check=True):
    result = subprocess.run(["git", "-C", folder, *args], capture_output=True)
    if check and result.returncode != 0:
        raise OSError(f"git {args[0]}: {result.stderr.decode(errors='replace').strip()[-300:]}")
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None


class GitRepositories:
    """Last fallback: the repositories in packages.txt. Each is cloned (without its large files)
    into <refs>/obj/git when a package is not in any registry."""

    def __init__(self, packages_file, work):
        self.work = work
        self.entries = []  # (url, branch)
        try:
            with open(packages_file, encoding="utf-8") as f:
                for line in f:
                    fields = line.split()
                    if fields and not fields[0].startswith("#"):
                        self.entries.append((fields[0], fields[1] if len(fields) > 1 else None))
        except OSError:
            pass
        self.clones = {}  # url -> (folder, head ref, {package name: path in repo}) or None

    def clone(self, url, branch):
        if url in self.clones:
            return self.clones[url]
        folder = os.path.join(self.work, re.sub(r"(\.git)?/*$", "", url).rstrip("/").split("/")[-1])
        try:
            if os.path.isdir(os.path.join(folder, "objects")):
                git(folder, "fetch", "--quiet", "--force", "--tags", "--prune", "origin",
                    "+refs/heads/*:refs/heads/*")
            else:
                shutil.rmtree(folder, ignore_errors=True)
                os.makedirs(self.work, exist_ok=True)
                result = subprocess.run(
                    ["git", "clone", "--quiet", "--bare", "--filter=blob:limit=1m",
                     *(["--branch", branch] if branch else []), url, folder], capture_output=True)
                if result.returncode != 0:
                    raise OSError(result.stderr.decode(errors="replace").strip()[-300:])
            head = f"refs/heads/{branch}" if branch else git(folder, "symbolic-ref", "HEAD").strip()
            names = {}
            for path in sorted(git(folder, "ls-tree", "-r", "--name-only", head).splitlines(),
                               key=lambda p: p.count("/")):
                parts = path.split("/")
                if parts[-1] != "package.json" or any(SKIP_DIR.search(p) for p in parts[:-1]):
                    continue
                try:
                    name = json.loads(git(folder, "show", f"{head}:{path}")).get("name")
                except (OSError, ValueError, AttributeError):
                    continue
                if name and name not in names:
                    names[name] = "/".join(parts[:-1])
            self.clones[url] = (folder, head, names)
        except OSError as e:
            warn(f"could not clone {url} ({e})")
            self.clones[url] = None
        return self.clones[url]

    def find(self, name):
        """(url, folder, head, package path) of the repository that has the package, or None."""
        def other_name(entry):
            return re.sub(r"(\.git)?/*$", "", entry[0]).split("/")[-1] != name
        for url, branch in sorted(self.entries, key=other_name):  # the repository named like the package first
            clone = self.clone(url, branch)
            if clone and name in clone[2]:
                return url, clone[0], clone[1], clone[2][name]
        return None

    @staticmethod
    def version_at(folder, rev, path):
        text = git(folder, "show", f"{rev}:{path + '/' if path else ''}package.json", check=False)
        try:
            return json.loads(text).get("version") if text else None
        except ValueError:
            return None

    def revision(self, folder, head, path, version):
        """The commit whose package.json has this version: a tag named after the version, else the
        last commit of the head branch with it. None if there is none."""
        tags = (git(folder, "tag", "--list", check=False) or "").split()
        for tag in sorted(tags, key=len):
            if re.fullmatch(rf"(.*[^\d.])?{re.escape(version)}", tag) and \
                    self.version_at(folder, f"refs/tags/{tag}", path) == version:
                return git(folder, "rev-parse", f"refs/tags/{tag}^{{commit}}").strip()
        if self.version_at(folder, head, path) == version:
            return git(folder, "rev-parse", head).strip()
        pattern = r'"version"[[:space:]]*:[[:space:]]*"' + re.escape(version).replace(r"\-", "-") + '"'
        log = git(folder, "log", "--format=%H", "-G", pattern, head, "--",
                  f"{path}/package.json" if path else "package.json", check=False) or ""
        for commit in log.split():
            if self.version_at(folder, commit, path) == version:
                return commit  # added here, removed by a later commit
            if self.version_at(folder, commit + "^", path) == version:
                return git(folder, "rev-parse", commit + "^").strip()  # last commit before the bump
        return None

    def fetch(self, name, version, refs):
        """Unpacks the package from its repository. Returns (folder, None) or (None, reason)."""
        found = self.find(name)
        if not found:
            return None, "not in the repositories of packages.txt"
        url, folder, head, path = found
        rev = self.revision(folder, head, path, version)
        exact = rev is not None
        if not exact:
            rev = git(folder, "rev-parse", head).strip()
            warn(f"{url} has no tag or commit with {name} {version}; using {head.split('/')[-1]} ({rev[:12]})")
        dest = os.path.join(refs, "packages", f"{name}@{version}" + ("" if exact else f"+git.{rev[:12]}"))
        if is_installed(dest):
            return dest, None

        def unpack(tmp):
            process = subprocess.Popen(["git", "-C", folder, "archive", "--format=tar", f"{rev}:{path}" if path else rev],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            with tarfile.open(fileobj=process.stdout, mode="r|") as tar:
                unpack_package(tar, tmp, 0)
            process.stdout.close()
            if process.wait() != 0:
                raise OSError(f"git archive: {process.stderr.read().decode(errors='replace').strip()[-300:]}")
        error = install_package(dest, {"git": url, "commit": rev, "path": path, "exact": exact}, unpack)
        return (None, error) if error else (dest, None)


def fetch_package(name, version, refs, registries, repositories):
    """Downloads and unpacks a package: from the first registry that has this version, else
    from its repository in packages.txt. Returns its folder, or None."""
    dest = os.path.join(refs, "packages", f"{name}@{version}")
    if is_installed(dest):
        return dest
    info(f"  fetching {name}@{version}")
    reasons = []
    for registry in registries.for_package(name):
        reason = registries.fetch(registry, name, version, dest)
        if not reason:
            return dest
        reasons.append(f"{registry}: {reason}")
    folder, reason = repositories.fetch(name, version, refs)
    if folder:
        return folder
    reasons.append(f"git: {reason}")
    warn(f"could not fetch {name}@{version} ({'; '.join(reasons)}); its types stay unresolved")
    return None


def resolve_dependencies(manifest, refs, packages_file):
    """Returns {name: (version, folder)} for all transitive registry dependencies."""
    registries = Registries()
    registries.add_scoped(manifest)
    repositories = GitRepositories(packages_file, os.path.join(refs, "obj", "git"))
    resolved, missing = {}, set()
    todo = list((manifest.get("dependencies") or {}).items())
    while todo:
        name, version = todo.pop(0)  # direct dependencies first
        if SKIP_PACKAGES.match(name) or not re.match(r"^\d", version):
            continue
        if name in resolved and version_tuple(resolved[name][0]) >= version_tuple(version):
            continue
        if (name, version) in missing:
            continue
        folder = fetch_package(name, version, refs, registries, repositories)
        if not folder:
            missing.add((name, version))
            continue
        resolved[name] = (version, folder)
        dependency = load_json(os.path.join(folder, "package.json"))
        registries.add_scoped(dependency)
        todo += list((dependency.get("dependencies") or {}).items())
    return resolved


# ---------------------------------------------------------------- dependency compile

class Assembly:
    def __init__(self, path, package):
        self.path = path
        self.dir = os.path.dirname(path)
        self.package = package
        self.data = load_json(path)
        self.name = self.data.get("name") or os.path.splitext(os.path.basename(path))[0]
        self.guid = None
        try:
            with open(path + ".meta", encoding="utf-8") as f:
                match = re.search(r"^guid:\s*(\w+)", f.read(), re.M)
                self.guid = match.group(1) if match else None
        except OSError:
            pass

    def wanted(self):
        data = self.data
        if SKIP_ASSEMBLY.search(self.name):
            return False
        if "UNITY_INCLUDE_TESTS" in (data.get("defineConstraints") or []):
            return False
        if any("TestRunner" in r for r in data.get("references") or []):
            return False
        return (data.get("includePlatforms") or []) != ["Editor"]


def find_assemblies(packages):
    """The asmdefs of the packages, and their asmrefs as (folder, referenced asmdef name or GUID).
    An asmref adds the scripts of its folder to an assembly, also one of another package."""
    assemblies, asmrefs = [], []
    for name, (version, folder) in sorted(packages.items()):
        for path in walk(folder):
            try:
                if path.endswith(".asmdef"):
                    assemblies.append(Assembly(path, name))
                elif path.endswith(".asmref"):
                    reference = load_json(path).get("reference")
                    if reference:
                        asmrefs.append((os.path.dirname(path), reference))
            except (ValueError, OSError) as e:
                warn(f"could not read {path} ({e})")
    return assemblies, asmrefs


def folder_sources(folder, all_dirs):
    """The .cs files that belong to the asmdef or asmref in folder: below it, not below a nested one."""
    nested = [d for d in all_dirs if d != folder and d.startswith(folder + os.sep)]
    return [p for p in walk(folder)
            if p.endswith(".cs") and not any(p.startswith(d + os.sep) for d in nested)]


def has_dotnet():
    try:
        subprocess.run(["dotnet", "--version"], capture_output=True, check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


PROJECT_TEMPLATE = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>netstandard2.1</TargetFramework>
    <AssemblyName>{name}</AssemblyName>
    <LangVersion>9.0</LangVersion>
    <Nullable>disable</Nullable>
    <ImplicitUsings>disable</ImplicitUsings>
    <AllowUnsafeBlocks>true</AllowUnsafeBlocks>
    <EnableDefaultItems>false</EnableDefaultItems>
    <GenerateAssemblyInfo>false</GenerateAssemblyInfo>
    <GenerateTargetFrameworkAttribute>false</GenerateTargetFrameworkAttribute>
    <ProduceReferenceAssembly>false</ProduceReferenceAssembly>
    <GenerateDependencyFile>false</GenerateDependencyFile>
    <DebugType>none</DebugType>
    <WarningLevel>0</WarningLevel>
    <TreatWarningsAsErrors>false</TreatWarningsAsErrors>
    <NoWarn>$(NoWarn);CS0436;CS1701;CS1702;CS8632;MSB3277</NoWarn>
    <EnableNETAnalyzers>false</EnableNETAnalyzers>
    <DefineConstants>{defines}</DefineConstants>
    <OutDir>{out}</OutDir>
  </PropertyGroup>
  <ItemGroup>
{items}  </ItemGroup>
</Project>
"""

_file_hashes = {}


def file_hash(path):
    """sha256 of a file's content, computed once per run."""
    if path not in _file_hashes:
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        _file_hashes[path] = digest.hexdigest()
    return _file_hashes[path]


def compile_key(assembly, package_dir, sources, references, analyzers, defines):
    """Hash of everything a compile depends on: the script's cache version and project template,
    the asmdef, the sources (path in the package and content), the content of the referenced
    assemblies and analyzers, and the defines. A change of any of them gives a new DLL."""
    digest = hashlib.sha256()

    def add(*values):
        for value in values:
            digest.update(value.encode("utf-8") + b"\0")
    add(COMPILE_CACHE_VERSION, PROJECT_TEMPLATE, assembly.name, file_hash(assembly.path))
    for path in sources:
        add("src", os.path.relpath(path, package_dir).replace(os.sep, "/"), file_hash(path))
    for kind, paths in (("ref", references), ("analyzer", analyzers)):
        for name, content in sorted((os.path.basename(p), file_hash(p)) for p in paths):
            add(kind, name, content)
    add("defines", *defines)
    return digest.hexdigest()[:16]


def compile_assembly(assembly, package_dir, sources, references, analyzers, defines, out_dir, work_dir):
    """Compiles one dependency assembly to a DLL. Returns the DLL path, or None on failure.

    The result is cached in <out_dir>/<assembly>/<key>/ (see compile_key): the DLL, or after a
    failed compile a .failed file with the compiler errors, whose warning is repeated on a cache hit.
    """
    key = compile_key(assembly, package_dir, sources, references, analyzers, defines)
    assembly_dir = os.path.join(out_dir, assembly.name)
    key_dir = os.path.join(assembly_dir, key)
    dll = os.path.join(key_dir, assembly.name + ".dll")
    failed = dll + ".failed"
    if os.path.exists(dll):
        return dll
    if os.path.exists(failed):
        with open(failed, encoding="utf-8", errors="replace") as f:
            warn(f"could not compile {assembly.name} ({assembly.package}, cached result {key}); "
                 f"its types stay unresolved. {f.read().strip()}")
        return None
    info(f"  compiling {assembly.name}" + (f" with {len(analyzers)} analyzers" if analyzers else ""))
    project_dir = os.path.join(work_dir, assembly.name)
    shutil.rmtree(project_dir, ignore_errors=True)
    os.makedirs(project_dir, exist_ok=True)
    items = "".join(f'    <Compile Include="{escape(p)}" />\n' for p in sources)
    items += "".join(
        f'    <Reference Include="{escape(os.path.splitext(os.path.basename(p))[0])}">'
        f"<HintPath>{escape(p)}</HintPath><Private>false</Private></Reference>\n" for p in references)
    items += "".join(f'    <Analyzer Include="{escape(p)}" />\n' for p in analyzers)
    project = os.path.join(project_dir, assembly.name + ".csproj")
    with open(project, "w", encoding="utf-8") as f:
        f.write(PROJECT_TEMPLATE.format(name=escape(assembly.name), defines=escape(";".join(defines)),
                                        out=escape(os.path.join(project_dir, "out") + os.sep), items=items))
    result = subprocess.run(
        ["dotnet", "build", project, "-c", "Release", "-nologo", "-v", "quiet", "-clp:NoSummary",
         "-nodeReuse:false", "-p:UseSharedCompilation=false"],
        capture_output=True, text=True)
    built = os.path.join(project_dir, "out", assembly.name + ".dll")
    # A new result replaces the results of older inputs.
    shutil.rmtree(assembly_dir, ignore_errors=True)
    os.makedirs(key_dir, exist_ok=True)
    if result.returncode != 0 or not os.path.exists(built):
        errors = list(dict.fromkeys(
            re.sub(r"\s*\[[^\]]*\.csproj\]$", "", l.strip()) for l in result.stdout.splitlines() if ": error " in l))
        message = (f"{len(errors)} errors:\n  " + "\n  ".join(errors[:20])
                   + ("\n  ..." if len(errors) > 20 else "")) if errors else result.stdout.strip()[-1000:]
        with open(failed, "w", encoding="utf-8") as f:
            f.write(message + "\n")
        warn(f"could not compile {assembly.name} ({assembly.package}); its types stay unresolved. {message}")
        return None
    shutil.copyfile(built, dll)
    shutil.rmtree(project_dir, ignore_errors=True)
    return dll


def build_dependencies(packages, engine, unity, refs):
    """Compiles the runtime assemblies of all dependency packages, in reference order."""
    versions = {name: version for name, (version, _) in packages.items()}
    plugins = [dll for _, folder in packages.values() for dll in precompiled_dlls(folder)]
    assemblies, asmrefs = find_assemblies(packages)
    wanted = [a for a in assemblies if a.wanted()]
    if not wanted:
        return plugins
    if not has_dotnet():
        warn("dotnet SDK not found; dependency packages are not compiled")
        return plugins
    if not engine:
        warn("no Unity Editor assemblies; dependency packages are not compiled")
        return plugins

    by_key = {}
    for a in assemblies:
        by_key[a.name] = a
        if a.guid:
            by_key["GUID:" + a.guid] = a
    all_dirs = [a.dir for a in assemblies] + [folder for folder, _ in asmrefs]
    built, done = {}, set()

    # Unity's analyzer scope: an analyzer below the folder of an asmdef applies to that assembly
    # and to the assemblies that reference it; any other analyzer applies to all assemblies.
    scoped_analyzers, global_analyzers = {}, []
    for _, folder in packages.values():
        for path in analyzer_dlls(folder):
            owners = [a for a in assemblies if path.startswith(a.dir + os.sep)]
            if owners:
                owner = max(owners, key=lambda a: len(a.dir))
                scoped_analyzers.setdefault(owner.name, []).append(path)
            else:
                global_analyzers.append(path)

    def analyzers_of(assembly):
        result = list(global_analyzers) + scoped_analyzers.get(assembly.name, [])
        for key in assembly.data.get("references") or []:
            dependency = by_key.get(key)
            if dependency:
                result += scoped_analyzers.get(dependency.name, [])
        return list(dict.fromkeys(result))

    def build(assembly):
        if assembly.name in done:
            return built.get(assembly.name)
        done.add(assembly.name)
        references = list(engine) + plugins
        for key in assembly.data.get("references") or []:
            dependency = by_key.get(key)
            if dependency and dependency.wanted():
                dll = build(dependency)
                if dll:
                    references.append(dll)
        sources = folder_sources(assembly.dir, all_dirs)
        for folder, reference in asmrefs:
            if by_key.get(reference) is assembly:
                sources += folder_sources(folder, all_dirs)
        if not sources:
            return None
        version, package_dir = packages[assembly.package]
        out_dir = os.path.join(refs, "lib", unity, f"{assembly.package}@{version}")
        work_dir = os.path.join(refs, "obj", unity, f"{assembly.package}@{version}")
        # DLLs and .failed files of the old, unkeyed cache layout.
        for old in glob.glob(os.path.join(out_dir, "*.dll")) + glob.glob(os.path.join(out_dir, "*.dll.failed")):
            os.remove(old)
        defines = unity_defines(unity) + BASE_DEFINES + version_defines(assembly.data, unity, versions)
        dll = compile_assembly(assembly, package_dir, sources, references, analyzers_of(assembly), defines,
                               out_dir, work_dir)
        if dll:
            built[assembly.name] = dll
        return dll

    for assembly in wanted:
        build(assembly)
    return plugins + sorted(built.values())


# ------------------------------------------------------------------------------ xref

def fetch_xref_map(url, base, dest):
    """Downloads a Unity xref map and rewrites its relative hrefs to absolute URLs."""
    if os.path.exists(dest):
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        text = download(url).decode("utf-8-sig")
    except (urllib.error.URLError, OSError) as e:
        warn(f"no xref map at {url} ({e}); these types get no links")
        return None
    out = io.StringIO()
    for line in text.splitlines():
        match = re.match(r"^(\s+href:\s*)(['\"]?)(.*?)\2\s*$", line)
        if match and not re.match(r"^[a-z]+://", match.group(3)):
            line = f"{match.group(1)}{match.group(2)}{base}{match.group(3)}{match.group(2)}"
        else:
            # The Scripting Reference map names generic types "NativeArray_1".
            match = re.match(r"^(\s+name:\s*')(\w+?)_\d+'\s*$", line)
            if match:
                line = f"{match.group(1)}{match.group(2)}'"
        out.write(line + "\n")
    with open(dest + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(out.getvalue())
    os.replace(dest + ".tmp", dest)
    return dest


def xref_maps(unity, packages, refs):
    maps = []
    folder = os.path.join(refs, "xref")
    base = f"{DOCS}/{unity}/Documentation/ScriptReference/"
    maps.append(fetch_xref_map(base + "xrefmap.yml", base, os.path.join(folder, f"unity-{unity}.yml")))
    for name, (version, package_dir) in sorted(packages.items()):
        short = f"{name}@{major_minor(version)}"
        source = package_source(package_dir)
        if source.get("registry", REGISTRIES[0]) == REGISTRIES[0] and "git" not in source:
            base = f"{DOCS}/Packages/{short}/"
        else:
            # Other packages: the xref map of a docfx site at their documentationUrl, if they have one.
            url = urllib.parse.urlsplit(load_json(os.path.join(package_dir, "package.json")).get("documentationUrl") or "")
            if url.scheme not in ("http", "https") or not url.netloc:
                continue
            path = url.path if url.path.endswith("/") or "." not in url.path.rsplit("/", 1)[-1] else url.path.rsplit("/", 1)[0]
            base = f"{url.scheme}://{url.netloc}{path.rstrip('/')}/"
        maps.append(fetch_xref_map(base + "xrefmap.yml", base, os.path.join(folder, f"{short}.yml")))
    return [m for m in maps if m]


# ------------------------------------------------------------------------------ main

def file_mappings(paths):
    """docfx file mappings (one per folder) for a list of absolute file paths."""
    folders = {}
    for path in paths:
        folders.setdefault(os.path.dirname(path), []).append(os.path.basename(path))
    return [{"src": folder.replace(os.sep, "/"), "files": files} for folder, files in folders.items()]


def find_package(repo, config):
    """Finds the UPM package folder: the docfx source folder that has a package.json."""
    docs = os.path.join(repo, "docs")
    candidates = []
    for entry in config.get("metadata") or []:
        for src in entry.get("src") or []:
            if isinstance(src, dict) and src.get("src"):
                candidates.append(os.path.normpath(os.path.join(docs, src["src"])))
    candidates += sorted(os.path.dirname(p) for p in glob.glob(os.path.join(repo, "*", "package.json")))
    for folder in candidates:
        manifest = os.path.join(folder, "package.json")
        if os.path.exists(manifest):
            return folder, load_json(manifest)
    return None, {}


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", help="package repository (contains docs/docfx.json)")
    parser.add_argument("--refs", default=os.environ.get("UNITY_REFS_DIR") or os.path.join(here, "..", ".unity-refs"),
                        help="cache folder for downloaded and compiled references")
    parser.add_argument("--editor-managed", default=os.environ.get("UNITY_EDITOR_MANAGED"),
                        help="Editor/Data/Managed of a Unity install (default: <refs>/editor/<unity>)")
    parser.add_argument("--default-unity", default=os.environ.get("UNITY_DEFAULT_VERSION") or DEFAULT_UNITY,
                        help="Unity version for packages without a \"unity\" field")
    parser.add_argument("--packages", default=os.path.join(here, "..", "packages.txt"),
                        help="package repositories to fetch dependencies from when no registry has them")
    parser.add_argument("--print-unity", action="store_true")
    parser.add_argument("--print-name", action="store_true")
    parser.add_argument("--print-version", action="store_true")
    args = parser.parse_args()

    repo = os.path.abspath(args.repo)
    refs = os.path.abspath(args.refs)
    source = os.path.join(repo, "docs", "docfx.json")
    config = load_json(source)
    package_dir, manifest = find_package(repo, config)
    unity = major_minor(manifest.get("unity") or args.default_unity)

    if args.print_unity:
        print(unity)
        return
    if args.print_name:
        print(manifest.get("name") or os.path.basename(repo))
        return

    if args.print_version:
        print(manifest.get("version") or "0.0.0")
        return

    info(f"{manifest.get('name', repo)}: Unity {unity}")
    engine = editor_references(args.editor_managed or os.path.join(refs, "editor", unity))
    if not engine:
        warn(f"no Unity {unity} Editor assemblies found; UnityEngine types stay unresolved")
    packages = resolve_dependencies(manifest, refs, args.packages)
    references = engine + build_dependencies(packages, engine, unity, refs)
    if package_dir:
        references += precompiled_dlls(package_dir)

    defines = unity_defines(unity) + BASE_DEFINES
    versions = {name: version for name, (version, _) in packages.items()}
    if package_dir:
        for path in walk(package_dir):
            if path.endswith(".asmdef"):
                defines += version_defines(load_json(path), unity, versions)
    defines = list(dict.fromkeys(defines))

    for entry in config.get("metadata") or []:
        # Tests and samples are not API: they reference NUnit and the test framework, which are not compiled here.
        for src in entry.get("src") or []:
            exclude = src.get("exclude") or []
            exclude = [exclude] if isinstance(exclude, str) else list(exclude)
            src["exclude"] = list(dict.fromkeys(exclude + NON_API))
        entry["references"] = list(entry.get("references") or []) + file_mappings(references)
        properties = dict(entry.get("properties") or {})
        properties.setdefault("AllowUnsafeBlocks", "true")
        existing = properties.get("DefineConstants")
        properties["DefineConstants"] = ";".join(([existing] if existing else []) + defines)
        entry["properties"] = properties

    build = config.setdefault("build", {})
    xref = build.get("xref") or []
    build["xref"] = ([xref] if isinstance(xref, str) else list(xref)) + xref_maps(unity, packages, refs)

    # The Doji logo and favicon live once at the site root (branding/, copied by publish.sh). The template puts the
    # relative path to the package root in front, so "../" points from there to the site root.
    metadata = build.setdefault("globalMetadata", {})
    metadata["_appLogoPath"] = "../branding/logo.png"
    metadata["_appFaviconPath"] = "../branding/favicon.ico"

    # Every package uses the modern template with the Doji theme in templates/doji (code blocks, tables, logo).
    theme = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "doji")
    build["template"] = ["default", "modern", theme.replace("\\", "/")]

    generated = os.path.join(repo, "docs", "docfx.generated.json")
    with open(generated, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
    info(f"  {len(references)} references, {len(build['xref'])} xref maps")
    print(generated)


if __name__ == "__main__":
    main()
