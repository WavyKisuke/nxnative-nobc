#!/usr/bin/env python3
# Windows replacement for dm/ios/tools/build_ipa.sh: the same unsigned all-in-one IPA (rewritten modules compiled into the executable, iOS shader libraries at DmIOS.app/msl,
# add-on content at DmIOS.app/aoc, the RomFS at DmIOS.app/romfs), built without Xcode:
#   xcodegen + xcodebuild   → LLVM clang (-target arm64-apple-ios26.0 -isysroot <iPhoneOS SDK>) per source file, linked by ld64.lld
#   Launcher.swift (SwiftUI) → win/ios/Launcher.m (UIKit, same dm_show_launcher contract), so no Swift toolchain is needed
#   actool (asset catalog)  → loose PNG icons named in CFBundleIcons (Pillow scales the game's icon.jpg)
#   sips / plutil           → Pillow / plistlib
#   make -n -B dmhost       → the source list of dm/host/Makefile, reproduced in host_sources() (checked against the Makefile text so an upstream change is noticed)
# Inputs: the same environment as build_ipa.sh (GAME, W, PATCHED, ROMFS, MSL_IOS, AOC, GFXAPI, DM_DISPLAY_NAME, DM_APP_VERSION, DM_BUNDLE_ID, DM_SHOW_FPS, DM_LANG, DM_ENV_FILE, DM_ICON, STD_FONT,
# DM_COPY_ROMFS: NO leaves the game files out of the IPA, as build_ipa.sh does for --romfs separate, and packs romfs.id for a RomFS image instead).
# Usage: win/build_app.py [output.ipa]   (--prepare-xcode is a Mac-only mode)
# It never signs: the sideloading tool (Sideloadly, AltStore, ...) signs the IPA, as with the upstream build.
import concurrent.futures as cf, hashlib, json, os, plistlib, re, shutil, subprocess, sys, time
from pathlib import Path
WIN = Path(__file__).resolve().parent
sys.path.insert(0, str(WIN))
import toolchain as tc

REPO = tc.REPO
DM = REPO / 'dm'
IOS = DM / 'ios'
HOST = DM / 'host'
sys.path.insert(0, str(DM / 'tools'))
import romfs as rfs   # the RomFS as a folder or as one DMROMFS1 image (nx_extract --romfs-image), read alike
import romfs_image as rimg   # the identity line a separate build packs as romfs.id (dm/host/romfs_identity.h)
import shader_lib   # an NVN game's libraries as one file b-<chain>.img beside/ instead of the folder b-<chain>/ (dm/tools/shader_lib.py)


def t(msg): print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)
def die(msg): t(f'FAIL: {msg}'); sys.exit(1)


def py(*args, env=None, capture=True):
    r = subprocess.run([sys.executable, *map(str, args)], capture_output=capture, text=True, env=env)
    if r.returncode: die(f'{Path(str(args[0])).name} {" ".join(map(str, args[1:]))}: {(r.stderr or r.stdout or "").strip()[-2000:]}')
    return (r.stdout or '').strip() if capture else ''


# ---- dm/host/Makefile, parsed (gen_build.py does the same from make -n on a Mac) ----
def _mk_var(mk, name):
    m=re.search(rf'^{name}\s*=(.*(?:\\\n.*)*)', mk, re.M)
    if not m: die(f'dm/host/Makefile: no {name}= line: update host_sources() in win/build_app.py')
    return m.group(1).replace('\\\n',' ')
def _expand(words, base):
    out=[]
    for w in words.split():
        if w.startswith('$(sort'): continue
        if w.startswith('$(wildcard'):
            pat=w[len('$(wildcard'):].strip(' )')
            out += sorted((base/pat.rsplit('/',1)[0]).glob(pat.rsplit('/',1)[1]), key=lambda x:x.name) if '/' in pat else sorted(base.glob(pat), key=lambda x:x.name)
        elif w in ('))',')'): continue
        else: out.append(base/w)
    return out
def host_sources(game_h_dir):
    """(sources, include dirs) from dm/host/Makefile SRC/GFX plus its static libs (libvpx, dav1d, opus, spirv-cross), as gen_build.py collects them"""
    mk=(HOST/'Makefile').read_text(encoding='utf-8')
    # SRC/GFX contain $(sort $(wildcard ...)) groups: expand each wildcard, keep plain names in order
    def parse(name):
        text=_mk_var(mk,name); out=[]
        for tok in re.findall(r'\$\(wildcard ([^)]+)\)|(\S+)', text):
            pat,plain=tok
            if pat:
                for one in pat.split():
                    d,g=one.rsplit('/',1) if '/' in one else ('.',one)
                    out += sorted((HOST/d).glob(g), key=lambda x: os.path.relpath(x,HOST).replace('\\','/'))
            elif plain not in ('$(sort','))',')'): out.append(HOST/plain)
        return out
    src=parse('SRC'); gfx=parse('GFX')
    tp=DM/'third_party'
    vpx=sorted((tp/'libvpx').rglob('*.c'), key=lambda x:x.as_posix())
    dav=tp/'dav1d'
    dav_src=sorted([x for x in (dav/'src').glob('*.c') if not x.name.endswith('_tmpl.c')]+[dav/'src/arm/cpu.c']+list((dav/'config/tmpl').glob('*.c'))
                   +[x for x in (dav/'src/arm/64').glob('*.S') if not x.name.endswith('_tmpl.S') and x.name!='util.S'], key=lambda x:x.as_posix())
    opus=sorted((tp/'opus').rglob('*.c'), key=lambda x:x.as_posix())
    spirv=sorted((tp/'spirv-cross').glob('*.cpp'), key=lambda x:x.name)
    incs=[]
    for tok in _mk_var(mk,'HOST_CFLAGS').replace('-I$(dir $(MSL_H))','-I@MSL@').replace('-I$(dir $(GAME_H))','-I@GAME@').split():
        if tok.startswith('-I'):
            d=tok[2:]
            if d=='$(dir': continue
            if d=='@MSL@': incs.append(Path(game_h_dir).parent/'host_msl'); continue
            if d=='@GAME@': incs.append(Path(game_h_dir)); continue
            d=d.replace('$(VPX)','../third_party/libvpx').replace('$(DAV1D)','../third_party/dav1d').replace('$(OPUS)','../third_party/opus'); incs.append((HOST/d).resolve())
    incs += [tp/'libvpx', tp/'libvpx/config', dav, dav/'include', dav/'config', tp/'opus', tp/'opus/include', tp/'opus/celt', tp/'opus/silk', tp/'opus/src', tp/'spirv-cross']
    files=[]
    for f in src+gfx+vpx+dav_src+opus+spirv:
        f=f.resolve()
        if f.stem.endswith('_mac'): continue
        if f.parent==(IOS/'Sources').resolve(): continue
        if f not in files: files.append(f)
    dirs=[]
    for f in files:
        if f.parent not in dirs: dirs.append(f.parent)
    seen=[]; 
    for i in incs+dirs:
        i=Path(i).resolve() if not str(i).endswith('host_msl') else Path(i)
        if i not in seen: seen.append(i)
    return files, seen

def host_frameworks():
    mk=(HOST/'Makefile').read_text(encoding='utf-8')
    return re.findall(r'-framework (\S+)', _mk_var(mk,'HOST_FRAMEWORKS'))

FRAMEWORKS_BASE = host_frameworks() + ['Photos','UIKit','Foundation','CoreGraphics','CoreFoundation']
IMPORT = re.compile(r'^\s*#\s*(?:import|include)\s*<(\w+)/', re.M)


def frameworks(sdk, files):
    fw_dir = sdk / 'System/Library/Frameworks'
    out = list(FRAMEWORKS_BASE)
    for f in files:
        if f.suffix not in ('.m', '.mm', '.c', '.cpp', '.h'): continue   # .mm too: DiscordPresence.mm imports Security/UserNotifications
        for name in IMPORT.findall(f.read_text(encoding='utf-8', errors='replace')):
            if name not in out and (fw_dir / f'{name}.framework').is_dir(): out.append(name)
    return [n for n in out if (fw_dir / f'{n}.framework').is_dir()]


# ---- compile + link ----
MCPU_CANDIDATES = ['apple-m1', 'apple-a14', 'apple-a13', 'apple-a12']   # the floor upstream pins (dm/ios/project.yml): newer CPUs promise I8MM/BF16/SME that dav1d then uses unconditionally, SIGILL on A14/M1
def pick_mcpu(clang, target, run=subprocess.run):
    """The first candidate this clang accepts, from the supported floor up (apple-m1, as upstream pins; never newer: see MCPU_CANDIDATES). The host assembly needs LSE atomics,
    which every Apple chip since A12 has. NXW_MCPU overrides."""
    want = os.environ.get('NXW_MCPU')
    for cpu in ([want] if want else MCPU_CANDIDATES):
        r = run([str(clang), '-target', target, f'-mcpu={cpu}', '-x', 'c', '-', '-fsyntax-only'], input='int nxw_mcpu_probe;', capture_output=True, text=True)
        if r.returncode == 0:
            if cpu != MCPU_CANDIDATES[0]: t(f'clang does not know -mcpu={MCPU_CANDIDATES[0]}; using -mcpu={cpu} (LSE atomics are present since apple-a12)')
            return cpu
    die(f'clang accepts none of {", ".join(MCPU_CANDIDATES)} for {target}: install a newer LLVM (or set NXW_MCPU to a CPU it knows with LSE atomics)')

def compile_all(clang, sdk, files, incs, obj_dir, extra_defs):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    common = ['-target', target, '-isysroot', str(sdk), '-Os', f'-mcpu={pick_mcpu(clang, target)}', '-w', '-fno-common', '-DNS_BLOCK_ASSERTIONS=1', *extra_defs] + [f'-I{i}' for i in incs]
    obj_dir.mkdir(parents=True, exist_ok=True)
    jobs, objs = [], []
    for f in files:
        name = f.name
        if f == (HOST / 'main.c').resolve(): flags = common + ['-std=gnu11', '-Dmain=dm_main']   # the host's main, started by main.m (project.yml compilerFlags)
        elif f.suffix == '.c': flags = common + ['-std=gnu11']
        elif f.suffix == '.m': flags = common + ['-std=gnu11', '-fobjc-arc']
        elif f.suffix == '.mm': flags = common + ['-std=c++17', '-fobjc-arc']
        elif f.suffix == '.cpp': flags = common + ['-std=c++17']
        elif f.suffix == '.S': flags = common
        else: continue
        flags += (['-DOPUS_BUILD','-DUSE_ALLOCA','-DHAVE_LRINTF','-DHAVE_LRINT','-DOPUS_ARM_MAY_HAVE_NEON_INTR','-DOPUS_ARM_PRESUME_NEON_INTR','-DOPUS_ARM_PRESUME_AARCH64_NEON_INTR'] if 'third_party/opus' in f.as_posix() else [])
        key = hashlib.sha256((str(f) + '\0' + '\0'.join(flags)).encode()).hexdigest()[:12]
        o = obj_dir / f'{f.stem}-{key}.o'
        objs.append(o)
        if o.exists() and o.stat().st_mtime >= f.stat().st_mtime and not dep_newer(o): continue
        jobs.append((f, o, flags))
    t(f'compile: {len(jobs)} of {len(objs)} files (clang {target})')
    def one(j):
        f, o, flags = j
        d = o.with_suffix('.d')
        r = subprocess.run([str(clang), *flags, '-MMD', '-MF', str(d), '-c', str(f), '-o', str(o) + '.tmp'], capture_output=True, text=True)
        if r.returncode == 0: os.replace(str(o) + '.tmp', o)
        return f, r
    bad = []
    with cf.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        for i, (f, r) in enumerate(ex.map(one, jobs), 1):
            if r.returncode: bad.append((f, r.stderr))
            if i % 50 == 0 or i == len(jobs): t(f'compile: {i}/{len(jobs)}')
    if bad:
        for f, err in bad[:5]: print(f'---- {f}\n' + '\n'.join(l for l in err.splitlines() if 'error' in l)[:3000], file=sys.stderr)
        die(f'{len(bad)} file(s) did not compile')
    return objs


def dep_newer(o):
    """True when a header the object was built from (its .d file) is newer than the object"""
    d = o.with_suffix('.d')
    if not d.exists(): return True
    mt = o.stat().st_mtime
    text = d.read_text(errors='replace').replace('\\\n', ' ')
    for dep in re.split(r'(?<!\\)\s+', text.split(':', 1)[-1]):
        dep = dep.replace('\\ ', ' ').strip()
        if dep and os.path.exists(dep) and os.path.getmtime(dep) > mt: return True
    return False


def link(clang, sdk, objs, fws, embed_flags, out):
    target = f'arm64-apple-ios{tc.setting("ios_deployment", tc.IOS_DEPLOYMENT)}'
    args = [str(clang), '-target', target, '-isysroot', str(sdk), '-fuse-ld=lld', '-fobjc-arc', '-Wl,-dead_strip', *(['-Wl,-adhoc_codesign'] if os.environ.get('NXW_ENTITLEMENTS', '1') != '0' and os.environ.get('DM_ENTITLEMENTS', 'default') != '' else []), '-o', str(out), *map(str, objs),
            '-Wl,-rpath,@executable_path/Frameworks', '-lobjc', '-lz', '-lc++', '-lsqlite3', *[x for f in fws for x in ('-framework', f)], *embed_flags]
    try: fixed = tc.fix_tbd_targets(sdk)   # an SDK extracted before the arm64e.x1 rewrite (win/toolchain.py): released ld64.lld rejects Xcode 27's slice name
    except OSError as e: die(f'cannot rewrite the SDK .tbd stubs for ld64.lld ({e}): re-extract the SDK with win/sdk/extract_xip.py into a writable folder')
    if fixed: t(f'rewrote arm64e.x1 targets in {fixed} SDK .tbd stubs for ld64.lld')
    rt = compat_rt_needed(clang)
    if rt:
        if not rt.exists():
            rt.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run([str(clang), '-target', target, '-isysroot', str(sdk), '-Os', '-c', str(WIN / 'ios/compat_rt.c'), '-o', str(rt)], capture_output=True, text=True)
            if r.returncode: print(r.stderr, file=sys.stderr); die('compat_rt.c')
        args.append(str(rt))
    t(f'link: {len(objs)} objects, {len(fws)} frameworks (ld64.lld)')
    if os.name == 'nt':   # 364 object paths overflow Windows' 32,767-char command line (WinError 206): pass them in a response file
        rsp = Path(out).parent.parent / 'link.rsp'   # beside Payload/, not inside DmIOS.app (it was packed into the IPA)
        rsp.parent.mkdir(parents=True, exist_ok=True)
        rsp.write_text('\n'.join('"' + str(o).replace('\\', '/') + '"' for o in objs) + '\n', encoding='utf-8')
        args = [a for a in args if a not in map(str, objs)] + [f'@{rsp}']
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode: print(r.stderr[-6000:], file=sys.stderr); die('link failed')


def compat_rt_needed(clang):
    """LLVM for Windows ships no Darwin compiler-rt (libclang_rt.ios.a), which provides __isPlatformVersionAtLeast for @available; win/ios/compat_rt.c stands in for it"""
    r = subprocess.run([str(clang), '-print-resource-dir'], capture_output=True, text=True)
    res = Path(r.stdout.strip()) if r.returncode == 0 else None
    if res and list(res.glob('lib/darwin/libclang_rt.ios.a')): return None
    return WIN / 'build' / 'compat_rt.o'


# ---- bundle ----
def info_plist(bundle_id, name, version, category, show_fps, lang, sdk_ver, sdk_build, icons, title_id=None, chain=None, commit=None, prewarm_url=None):
    p = {
        'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': 'DmIOS', 'CFBundleIdentifier': bundle_id, 'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': 'DmIOS', 'CFBundleDisplayName': name, 'CFBundlePackageType': 'APPL', 'CFBundleShortVersionString': version, 'CFBundleVersion': version,
        'CFBundleSupportedPlatforms': ['iPhoneOS'], 'DTPlatformName': 'iphoneos', 'DTPlatformVersion': sdk_ver, 'DTSDKName': f'iphoneos{sdk_ver}', 'DTSDKBuild': sdk_build,
        'MinimumOSVersion': tc.setting('ios_deployment', tc.IOS_DEPLOYMENT), 'LSRequiresIPhoneOS': True, 'UIDeviceFamily': [1, 2], 'UIRequiredDeviceCapabilities': ['arm64'],
        # dm/ios/project.yml info.properties
        'UILaunchStoryboardName': '', 'UILaunchScreen': {}, 'UIFileSharingEnabled': True, 'LSSupportsOpeningDocumentsInPlace': True,
        'UISupportedInterfaceOrientations': ['UIInterfaceOrientationLandscapeRight', 'UIInterfaceOrientationLandscapeLeft'],
        'UISupportedInterfaceOrientations~ipad': ['UIInterfaceOrientationPortrait', 'UIInterfaceOrientationPortraitUpsideDown', 'UIInterfaceOrientationLandscapeRight', 'UIInterfaceOrientationLandscapeLeft'],
        'UIRequiresFullScreen': True, 'UIStatusBarHidden': True, 'UIViewControllerBasedStatusBarAppearance': False, 'LSApplicationCategoryType': category,
        'DMShowFPS': show_fps, 'DMLanguage': lang, 'LSSupportsGameMode': True, 'GCSupportsControllerUserInteraction': True,
        'NSPhotoLibraryAddUsageDescription': 'Saves the screenshots you take in the game to your photo library.',
        'NSBluetoothAlwaysUsageDescription': 'Plays Nintendo Switch 2 controllers over Bluetooth while you hold Sync on one.',
        'NSLocalNetworkUsageDescription': 'Finds other players on this Wi-Fi for local play.', 'NSBonjourServices': ['_http._tcp'],
        'GCSupportedGameControllers': [{'ProfileName': 'ExtendedGamepad'}], 'CADisableMinimumFrameDurationOnPhone': True,
        'UIApplicationSceneManifest': {'UIApplicationSupportsMultipleScenes': False, 'UISceneConfigurations': {'UIWindowSceneSessionRoleApplication': [
            {'UISceneConfigurationName': 'Default', 'UISceneDelegateClassName': 'SceneDelegate'}],
            'UIWindowSceneSessionRoleExternalDisplayNonInteractive': [
            {'UISceneConfigurationName': 'TV', 'UISceneDelegateClassName': 'DmTVSceneDelegate'}]}},
    }
    # The data ZIP import (win/ios/DataHelp.m) runs as a continued-processing task on iOS 26 and later: it goes on in the background with a Live Activity. Its identifiers are
    # <bundle ID>.import.<n> (a signer that changes the bundle ID makes the request fail, and the import runs in the foreground instead)
    if title_id: p['DMTitleID'] = title_id   # build_ipa.sh stamps both; the host logs them at start
    if chain: p['DMChain'] = chain
    if commit: p['DMCommit'] = commit
    if prewarm_url: p['DMPrewarmUploadURL'] = prewarm_url
    p['BGTaskSchedulerPermittedIdentifiers'] = [f'{bundle_id}.import.*']
    p['UIBackgroundModes'] = ['processing']
    if icons:
        # loose PNGs, no Assets.car: CFBundleIconName would point at a catalog that is not in the bundle
        p['CFBundleIcons'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60']}}
        p['CFBundleIcons~ipad'] = {'CFBundlePrimaryIcon': {'CFBundleIconFiles': ['AppIcon60x60', 'AppIcon76x76', 'AppIcon83.5x83.5']}}
    return p


ICONS = [('AppIcon60x60@2x.png', 120), ('AppIcon60x60@3x.png', 180), ('AppIcon76x76@2x~ipad.png', 152), ('AppIcon83.5x83.5@2x~ipad.png', 167), ('AppIcon.png', 1024)]


def make_icons(src, app):
    try: from PIL import Image
    except ImportError: t('no app icon: Pillow is not installed (pip install pillow); the home-screen icon stays blank'); return False
    im = Image.open(src).convert('RGB')
    side = min(im.size); im = im.crop(((im.width - side) // 2, (im.height - side) // 2, (im.width + side) // 2, (im.height + side) // 2))   # centre square, as build_ipa.sh
    for name, px in ICONS: im.resize((px, px), Image.LANCZOS).save(app / name, 'PNG')
    t(f'app icon: {src}')
    return True


_LISTED = {}
def library_has(lib):
    """Whether the NVN library at lib (the folder b-<chain>/, its one file b-<chain>.img, or both --
    shader_lib.view picks, as build_ipa.sh's lib_has does) holds a shader library. The upstream full
    build packs the folder into the image and removes it, so a folder glob sees nothing (WavyPorts
    run #10: merge and the full build passed, then this check died on shader/ios/b-<chain>)."""
    return shader_lib.has_library(lib)


def library_stamp(lib):
    """The library's inputs.tsv lines, from the folder or inside the image; [] when it has none"""
    stamp = shader_lib.view(lib) / 'inputs.tsv'
    return stamp.read_text(encoding='utf-8').splitlines() if stamp.is_file() else []


def chain_table_ok(path, chain, inputs):
    """Whether a c1_full.tsv / cb_extent.tsv header names this library: exactly
    '# chain b-<chain> inputs <digest>' (c1_guard.py write_table today), or that plus a space and
    more (older tables carried a clock stamp). build_ipa.sh and the host accept both; requiring the
    trailing space alone rejected every current table (WavyPorts run #11)."""
    try: head = Path(path).read_text(encoding='utf-8', errors='replace').partition('\n')[0]
    except OSError: return False
    want = f'# chain b-{chain} inputs {inputs}'
    return head == want or head.startswith(want + ' ')


def ensure_chain_tables(gd, msl_ios, msldir, chain, inputs, game):
    """c1_full.tsv and cb_extent.tsv in the profile folder, naming these libraries. The upstream
    full build ([4/6]) already makes both from its Mac outputs (chain_tables); this is the same
    regeneration at the pack check, from the merged Mac library beside the iOS one
    (<shader>/cache/b-<chain>.img), for a profile folder that did not get them. Never invents a
    header: without a stamped Mac library matching game+inputs it dies as before."""
    gd, msl_ios = Path(gd), Path(msl_ios)
    tables = (('c1_full.tsv', 'c1_guard.py'), ('cb_extent.tsv', 'cb_extent.py'))
    stale = [(name, tool) for name, tool in tables if not chain_table_ok(gd / name, chain, inputs)]
    if not stale: return
    mac = msl_ios.parent / 'cache' / msldir
    lines = library_stamp(mac)
    if f'game\t{game}' not in lines or f'inputs\t{inputs}' not in lines:
        die(f'{gd / stale[0][0]} is missing or not made from these libraries (chain {chain}, inputs {inputs})')
    for name, tool in stale:
        t(f'{name} missing or stale: making it from the merged Mac shader outputs ({mac})')
        py(DM / 'gfx/tools' / tool, mac, gd / name,
           env=dict(os.environ, DMSH_TABLE_MEMO=str(msl_ios.parent / 'cache')))
        if not chain_table_ok(gd / name, chain, inputs):
            die(f'{gd / name} is missing or not made from these libraries (chain {chain}, inputs {inputs})')


def profile_tables(gd, dmres, gfx, capture=False, side_dir=None):
    """Copy the profile tables into DmIOS.app/dm, exactly as build_ipa.sh program_tables does.
    Required (NVN): shader_map.tsv, c1_full.tsv. Optional: cb_extent.tsv, bc3_keep_rgba8.tsv,
    shader_pairs.tsv, pso_pairs.tsv (the split's side copy beside the shader package when the
    profile has none), and the prewarm seed list pso_manifest.tsv(.gz) -- a game with no recorded
    seeds yet ships without one (build_ipa.sh logs and goes on; requiring it killed WavyPorts
    run #12 for Guilty Gear, whose derived profile has no manifest). Returns copied names."""
    gd, dmres = Path(gd), Path(dmres); copied = []
    def copy(src, name=None):
        shutil.copy2(src, dmres / (name or Path(src).name)); copied.append(name or Path(src).name)
    if gfx == 'nvn':
        for f in ('shader_map.tsv', 'c1_full.tsv'):
            if (gd / f).exists(): copy(gd / f)
            elif not capture: die(f'{gd / f} is missing: the shader build did not write the profile tables')
        if (gd / 'cb_extent.tsv').exists(): copy(gd / 'cb_extent.tsv')
        else: t(f'no {gd}/cb_extent.tsv: the host copies whole uniform bindings')
        if (gd / 'bc3_keep_rgba8.tsv').exists(): copy(gd / 'bc3_keep_rgba8.tsv')
        for f in ('shader_pairs.tsv', 'pso_pairs.tsv'):
            src = gd / f
            if not src.exists() and side_dir is not None: src = Path(side_dir) / f
            if src.exists(): copy(src, f)
    elif gfx != 'none' and (gd / 'shader_map.tsv').exists():
        copy(gd / 'shader_map.tsv')
    if (gd / 'pso_manifest.tsv.gz').exists(): copy(gd / 'pso_manifest.tsv.gz')
    elif (gd / 'pso_manifest.tsv').exists(): copy(gd / 'pso_manifest.tsv')
    else: t(f'no {gd}/pso_manifest.tsv(.gz): no bundled prewarm seed list')
    return copied


def skip_pulling(env, pso, profile_pull='0'):
    """Whether the pulling vertex libraries (<key>_bp.metallib) stay out of the IPA, as
    build_ipa.sh: kept by default (the device can enable Metal 4/prebuild at run time even when
    the profile defaults it off), always kept with an offline pipeline archive, omitted only on
    IOS_PULL=0. The older fork inverted the default, dropping them unless pso_mtl4/IOS_PULL=1."""
    if pso: return False
    return env.get('IOS_PULL', '1') == '0'


def library_part(lib, msldir, work, skip_bp):
    """(path inside a split data folder, source) for the NVN library: the image as msl/b-<chain>.img
    (the host reads it there, nvn_mtl.m), a subset image under work when the pulling libraries must
    stay out of it, else the folder as msl/b-<chain>"""
    view = shader_lib.view(lib)
    if not str(view).endswith('.img'): return f'msl/{msldir}', Path(lib)
    if skip_bp and any(p.name.endswith('_bp.metallib') for p in view.iterdir()):
        dst = Path(work) / f'{msldir}.img'; dst.parent.mkdir(parents=True, exist_ok=True)
        shader_lib.subset(lib, dst, ('_bp.metallib',))
        return f'msl/{msldir}.img', dst
    return f'msl/{msldir}.img', Path(view)


def library_size(lib):
    """Bytes of the NVN library: the image file, or the folder's files"""
    view = shader_lib.view(lib)
    return Path(view).stat().st_size if str(view).endswith('.img') else sum(n for _, _, n in list_files(lib))


def list_files(src):
    """[(path, path relative to src with '/', size)] of a folder, by os.scandir (on Windows the sizes come with the listing, no stat per file: TotK's RomFS is 300,000 files).
    Listed once per build"""
    src = Path(src)
    if src in _LISTED: return _LISTED[src]
    if src.is_file():   # a one-file library (b-<chain>.img) in a split build: itself, at the part's path
        _LISTED[src] = [(str(src), '', src.stat().st_size)]; return _LISTED[src]
    out, stack = [], [(str(src), '')]
    while stack:
        d, rel = stack.pop()
        with os.scandir(d) as it:
            for e in it:
                r = rel + e.name
                if e.is_dir(follow_symlinks=False): stack.append((e.path, r + '/'))
                else: out.append((e.path, r, e.stat(follow_symlinks=False).st_size))
    out.sort(key=lambda x: x[1]); _LISTED[src] = out
    return out


def split_data(data, parts, stamp, name, skip_suffix=()):
    """Fill the data folder of a split build: {path inside it: source folder}. Files are hard-linked (no disk space) on several threads, and copied where links fail
    (another drive). A folder that a build with the same stamp and the same files filled is kept as it is; otherwise it is made again in <folder>.partial and swapped in,
    so it never mixes files from two builds. Returns (files, bytes)"""
    import concurrent.futures as cf
    todo = [(f, f'{rel}/{r}' if r else rel, n) for rel, src in parts.items() for f, r, n in list_files(src) if not r.endswith(tuple(skip_suffix))]
    count, size = len(todo), sum(n for _, _, n in todo)
    sig = stamp + f'files\t{count}\nbytes\t{size}\n'
    if (data / 'nxw_data.tsv').is_file() and (data / 'nxw_data.tsv').read_text(encoding='utf-8') == sig:
        t(f'split build: reusing the data folder {data} ({count:,} files, {size / 2**30:.2f} GB, the same build)')
        return count, size
    t(f'split build: game files and shader libraries go to {data} ({count:,} files, hard links on {min(32, (os.cpu_count() or 4) * 2)} threads)')
    tmp = data.with_name(data.name + '.partial')
    if tmp.exists(): shutil.rmtree(tmp)
    for d in sorted({str(Path(r).parent) for _, r, _ in todo}): (tmp / d).mkdir(parents=True, exist_ok=True)
    def one(item):
        f, r, _ = item; dst = tmp / r
        try: os.link(f, dst)
        except OSError: shutil.copy2(f, dst)
    with cf.ThreadPoolExecutor(min(32, (os.cpu_count() or 4) * 2)) as ex: list(ex.map(one, todo, chunksize=256))
    (tmp / 'nxw_data.tsv').write_text(sig, encoding='utf-8')
    (tmp / 'README.txt').write_text(
        f'{name}: game data for the split IPA\n\n'
        'Install the IPA, open it once, then copy this whole folder (or its contents) into the app\'s Documents:\n'
        '  - Windows: Apple Devices app (or iTunes) > your iPhone/iPad > Files > the app > drag this folder in\n'
        '  - iPhone/iPad: Files app > On My iPhone/iPad > the app (from a USB drive, a network share or iCloud Drive)\n'
        'Then fully close and reopen the app. Re-signing the IPA later does not touch these files.\n'
        'Copy the data folder again only after a new build of the same game (nxw_data.tsv names the build).\n', encoding='utf-8')
    if data.exists(): shutil.rmtree(data)
    os.replace(tmp, data)
    t(f'data folder: {count:,} files, {size / 2**30:.2f} GB')
    return count, size


def romfs_maps(copy_romfs, romfs, image, identity_path, game, version, pkg):
    """The pack_ipa maps for the game files, as build_ipa.sh makes them. DM_COPY_ROMFS=NO (--romfs separate) leaves them out of the IPA: the app takes
    Documents/romfs.img, and for a RomFS image the IPA carries only romfs.id, the image's identity (size + index hash), so main.m accepts only that image.
    A RomFS folder has no image to name yet, so such a build carries no identity and accepts any complete image. The shader libraries are not game
    files: they stay in the IPA either way (unlike --split-data, which moves them to the data folder too)."""
    if copy_romfs != 'NO':
        return [f'Payload/DmIOS.app/romfs.img={romfs}' if image else f'Payload/DmIOS.app/romfs={romfs}']   # main.m romfs_locate opens <App>/romfs.img (build_ipa.sh)
    t('no game files in the IPA (DM_COPY_ROMFS=NO): the app takes Documents/romfs.img')
    if not image: return []
    try: line = rimg.identity(romfs, game, version, pkg)
    except (OSError, ValueError) as e: die(f'identity of {romfs}: {e}')
    identity_path = Path(identity_path); identity_path.parent.mkdir(parents=True, exist_ok=True)
    identity_path.write_text(line + '\n', encoding='utf-8')
    t(f'game files identity: {line}')
    return [f'Payload/DmIOS.app/romfs.id={identity_path}']



def data_help_plist(split, copy_romfs, romfs, image, out_stem, data_size):
    """Info.plist keys for the no-game-files screen (win/ios/DataHelp.m, drawn like the launcher): a split build names its data folder, a
    separate build (--romfs separate) flags the one RomFS image beside the IPA so the screen asks for the .img, not a romfs/msl/aoc folder
    the artifact does not contain. data_size is that folder's/image's byte size, shown before the import starts."""
    size = f'{data_size / 2**30:.1f} GB' if data_size >= 2**30 else f'{data_size / 2**20:.0f} MB'
    if split and split != '0':
        return {'NXWDataFolder': Path(split).name if split not in ('1', 'YES') else out_stem + '-data', 'NXWDataSize': size}
    if copy_romfs == 'NO':
        return {'NXWSeparateRomFS': True, 'NXWDataSize': size}
    return {}

def nro_manifest(patched):
    """(mapped, refused) counts from <patched>/nro.tsv, or None when there is no manifest. The rewrite stage collects the NROs a game registers
    in RomFS *.nrr files (scripts/build_ipa_from_nsp.py collect_nros -> dm/tools/nro_collect.py, which the Windows/Linux driver runs through
    upstream's rewrite); gen_embed.py embeds the mapped ones and dm/nro.tsv tells the host about both. A refused row is an online SDK
    (Epic Online Services) the host never loads: the game plays offline, so 0 mapped + 1 refused is a complete Guilty Gear/Hades pack,
    while a missing manifest for a game with NRRs means collection was skipped and every LoadModule would fail on device."""
    tab = Path(patched) / 'nro.tsv'
    if not tab.is_file(): return None
    rows = [l.split('\t')[0] for l in tab.read_text(encoding='utf-8').splitlines() if l.strip() and not l.startswith('#')]
    return rows.count('refused'), [r for r in rows if r != 'refused']   # (refused, mapped names)


def check_nros(patched, romfs):
    """Verify NRO collection reached the app build (Windows/Linux): a RomFS with *.nrr registrations must have a manifest beside the
    rewritten modules, and every mapped NRO must have its rewritten image for gen_embed.py. Returns a log line."""
    nrrs = [p for p in rfs.Path(romfs).rglob('*.nrr') if p.is_file()]
    man = nro_manifest(patched)
    if man is None:
        if nrrs: die(f'the RomFS registers NROs ({len(nrrs)} .nrr file(s)) but {patched}/nro.tsv is missing: NRO collection did not run in the rewrite stage (dm/tools/nro_collect.py)')
        return 'NRO: no .nrr registrations in the RomFS, no manifest'
    refused, mapped = man
    missing = [n for n in mapped if not (Path(patched) / f'{n}.patched.bin').is_file()]
    if missing: die(f'nro.tsv maps {", ".join(missing)} but {patched} has no rewritten image for them (patch_nso.py did not rewrite the collected NROs)')
    return f'NRO: {len(mapped)} mapped, {refused} refused (online SDK, plays offline) from {len(nrrs)} .nrr file(s)'


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--prepare-xcode': die('--prepare-xcode makes an Xcode project: it needs a Mac (this Windows build packs the IPA directly)')
    env = os.environ
    game = env.get('GAME') or die('GAME is not set')
    w = Path(env.get('W') or die('W is not set: W=<NSP folder>/<title ID>-work'))
    sys.path.insert(0, str(DM / 'games')); import game as gm
    prof = gm.load(game)
    gd = prof.dir
    gp = lambda k: prof.get(k)
    if not (gd / 'game.tsv').exists(): die(f'no game profile {gd}/game.tsv')
    pkg = gp('package')
    patched = Path(env.get('PATCHED') or w / f'build/patched_{pkg}')
    romfs = rfs.Path(env.get('ROMFS') or rfs.source(w / f'data/{pkg}'))   # <extraction>/RomFS.img, else the RomFS folder (build_ipa.sh)
    image = rfs.is_image(romfs)
    msl_ios = Path(env.get('MSL_IOS') or w / 'build/ios/dmsh_b')
    aoc = Path(env['AOC']) if env.get('AOC') else (None if 'AOC' in env else w / 'data/aoc')
    out_ipa = Path(sys.argv[1]) if len(sys.argv) > 1 else w.parent / gp('ipa')
    marker = gp('romfs_marker')
    # version-aware modules (build_ipa.sh: game.py modules GAME PATCHED, main's build row)
    mods = py(DM / 'games/game.py', 'modules', game, patched).split() if (patched / 'main.fixups.tsv').exists() else gp('modules').split()
    nacp = w / 'data/v0/control.nacp'
    if not nacp.exists(): nacp = romfs.parent / 'control.nacp'
    vnacp = romfs.parent / 'control.nacp'
    if not vnacp.exists(): vnacp = w / 'data/v0/control.nacp'
    control = Path(env['CONTROL']) if env.get('CONTROL') else vnacp   # languages control (build_ipa.sh CONTROL)
    for var in ('PROGRAMS_TSV', 'DM_IOS_ROMFS_OVERLAY', 'DM_IOS_VARIANT'):
        if env.get(var): die(f'{var} is not supported by the Windows app build yet (build_ipa.sh packs it; refusing to ship without it silently)')
    if env.get('DM_SHADER_FILES') == '1': die('DM_SHADER_FILES=1 is not supported by the Windows app build yet (pack_ipa.py --shader-files)')
    name = env.get('DM_DISPLAY_NAME') or py(DM / 'tools/nacp.py', nacp)
    r = subprocess.run([sys.executable, str(DM / 'tools/nacp.py'), '--version', str(vnacp)], capture_output=True, text=True)
    version = env.get('DM_APP_VERSION') or (r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else '1.0')
    bundle_id = env.get('DM_BUNDLE_ID') or f'org.nxnative.{game.lower()}'
    prefix = env.get('NXW_BUNDLE_PREFIX')   # the Windows driver's default prefix (org.nxnativewindows), unless --bundle-id named an ID
    if prefix and bundle_id.startswith('org.nxnative.'): bundle_id = prefix.rstrip('.') + bundle_id[len('org.nxnative'):]
    show_fps = env.get('DM_SHOW_FPS', '0') in ('1', 'YES')
    lang = env.get('DM_LANG') or 'en-US'

    for m in mods:
        if not ((patched / f'{m}.patched.bin').exists() and (patched / f'{m}.fixups.tsv').exists()): die(f'no rewritten module {patched}/{m} (run dm/tools/patch_nso.py first)')
    if not (romfs / marker).exists(): die(f'no RomFS at {romfs} (missing {marker})')
    if image and env.get('NXW_MODS_ROMFS'): die('mods\' RomFS folders are laid over a RomFS folder, and this extraction is one RomFS image (RomFS.img)')
    if image and env.get('NXW_SPLIT_DATA', '') not in ('', '0'): die('a split build copies the RomFS as a folder, and this extraction is one RomFS image (RomFS.img): build without --split-data')
    if env.get('DM_COPY_ROMFS') == 'NO' and env.get('NXW_SPLIT_DATA', '') not in ('', '0'):
        die('--romfs separate (DM_COPY_ROMFS=NO) and --split-data are two different splits: separate keeps the shader libraries in the IPA and takes Documents/romfs.img, split-data moves game files and shaders to a data folder: use one')
    if env.get('NXW_MODS_ROMFS'):   # mods' RomFS folders (win/mods.py): hard links of the game's files with the mods' laid over them
        import mods
        romfs = mods.overlay_romfs(romfs, env['NXW_MODS_ROMFS'].split(os.pathsep), w / 'build/romfs_mods', log=t)
    hdr = (DM / 'gfx/nvn/dmsh_chain.h').read_text(encoding='utf-8')
    v = (re.search(r'^#define DMSH_CHAIN "(.*)"', hdr, re.M) or die('no DMSH_CHAIN in dmsh_chain.h')).group(1)
    gfx = env.get('GFXAPI') or ('nvn' if library_has(msl_ios / f'b-{v}') else 'vulkan' if (msl_ios / 'vk/vk_shaders.metallib').exists()
                                else 'gl' if (msl_ios / 'gl/gl_shaders.metallib').exists() else 'nvn')
    capture = env.get('NXW_CAPTURE_IPA') == '1'   # a capture IPA: no shader libraries (the game runs only to compile its run-time shaders, which its env.txt has the host save)
    if capture:
        msldir = {'vulkan': 'vk', 'gl': 'gl'}.get(gfx, f'b-{v}'); msl_ios = w / 'build/ios/empty_msl'; (msl_ios / msldir).mkdir(parents=True, exist_ok=True)
        t('capture IPA: no shader libraries; the game saves the shaders it compiles at run time into Documents')
    elif gfx == 'vulkan':
        if not (msl_ios / 'vk/vk_shaders.metallib').exists(): die(f'no iOS Vulkan shader library {msl_ios}/vk')
        msldir = 'vk'
    elif gfx == 'gl':
        if not (msl_ios / 'gl/gl_shaders.metallib').exists(): die(f'no iOS GL shader library {msl_ios}/gl')
        msldir = 'gl'
    elif gfx == 'none':
        msldir = None   # shaderless game: no library check, no msl/ packed (build_ipa.sh)
    else:
        msldir = f'b-{v}'
        if not library_has(msl_ios / msldir): die(f'no iOS shader libraries {msl_ios}/{msldir}')
        inputs = py(DM / 'gfx/tools/dmsh_chain.py', '--inputs', env=dict(env, DM_GAME=game))
        lines = library_stamp(msl_ios / msldir)
        if f'game\t{game}' not in lines or f'inputs\t{inputs}' not in lines: die(f'the iOS shader libraries {msl_ios}/{msldir} are not a full build from this profile\'s current tables (inputs {inputs})')
        ensure_chain_tables(gd, msl_ios, msldir, v, inputs, game)

    sdk = tc.ios_sdk() or die('no iPhoneOS SDK: set NXW_IOS_SDK (win/sdk/extract_xip.py extracts it from Xcode.xip)')
    clang = tc.llvm_tool('clang') or die('no clang: install LLVM for Windows (https://github.com/llvm/llvm-project/releases)')
    if not tc.llvm_tool('ld64.lld'): die('no ld64.lld in the LLVM folder')
    sdk_ver, sdk_build = tc.sdk_settings(sdk)
    t(f'app: {name} {version} ({bundle_id}), language {lang}{", frame-rate counter on" if show_fps else ""}; SDK {sdk.name} {sdk_ver} {sdk_build}')

    base = w / 'build/ios/win'
    gen, app = base / 'Gen', base / 'Payload/DmIOS.app'
    if gen.exists(): shutil.rmtree(gen)
    if app.exists(): shutil.rmtree(app)
    (gen / 'profile').mkdir(parents=True); app.mkdir(parents=True)
    t('generate Gen/ (profile header, embedded modules, tables)')
    py(DM / 'games/game.py', 'header', game, gen / 'profile/game_profile.h')
    t(check_nros(patched, romfs))   # before gen_embed embeds the mapped NROs: a missing manifest fails here, not on device
    jit = romfs.parent / 'jit/jit.img'
    flags = py(IOS / 'tools/gen_embed.py', *(['--jit', jit] if jit.exists() else []), patched, gen / 'embed.S', *mods)
    es = gen / 'embed.S'
    es.write_text(re.sub(r'\.incbin "([^"]*)"', lambda m: '.incbin "' + m.group(1).replace('\\', '/') + '"', es.read_text(encoding='utf-8')), encoding='utf-8')   # assembler strings take \ as an escape

    dmres = app / 'dm'; dmres.mkdir()
    for pat in ('*.fixups.tsv', '*.gates.tsv', '*.cuts.tsv', '*.obs.tsv'):
        for f in patched.glob(pat): shutil.copy2(f, dmres)
    if (patched / 'nro.tsv').exists(): shutil.copy2(patched / 'nro.tsv', dmres)
    # profile tables as build_ipa.sh program_tables (pso_manifest optional; side_dir is the split's
    # copies beside the shader package, <shader>/pso_pairs.tsv, for a profile without the table)
    profile_tables(gd, dmres, gfx, capture, side_dir=msl_ios.parent)
    # the game's control data, which the host answers control-property queries from (build_ipa.sh
    # copies the packed version's, beside the RomFS; the older fork looked in the profile/patched
    # folders, where it never is, and shipped without it silently)
    if control.exists(): shutil.copy2(control, dmres / 'control.nacp')
    else: t(f'[RED] no control data at {control}: fs::GetCacheStorageMax fails in the app')
    for f in patched.glob('*.exefs.tsv'): shutil.copy2(f, dmres)
    # The pipeline archive made offline (dm/gfx/tools/pso_offline.py, as build_ipa.sh): the base of every shader pair compiled by metal-tt (Metal Developer Tools for Windows has it)
    # for each GPU architecture in DM_PSO_GPUS (comma-separated; none = no archive). Default: g18p for a game whose profile sets pso_mtl4 on (only the Metal 4 path reads it), else none
    pso = None
    gpus = env['DM_PSO_GPUS'] if 'DM_PSO_GPUS' in env else ('g18p' if prof.get('pso_mtl4', 'off') == 'on' else 'none')
    pairs_src = gd / 'shader_pairs.tsv' if (gd / 'shader_pairs.tsv').exists() else msl_ios.parent / 'shader_pairs.tsv'
    if gfx == 'nvn' and not capture and gpus and gpus != 'none' and pairs_src.exists():
        pso = w / 'build/ios/pso/bundle'
        t(f'pipeline archive for {gpus} (metal-tt; minutes when its inputs changed)')
        r = subprocess.run([sys.executable, str(DM / 'gfx/tools/pso_offline.py'), '--game', game, '--msl', str(msl_ios / msldir), '--out', str(pso), '--work', str(w / 'build/ios/pso/work'),
                            '--gpu', gpus] + (['--os-min', env['DM_PSO_IOS_MIN']] if env.get('DM_PSO_IOS_MIN') else []))
        if r.returncode:   # an optimization only (build_ipa.sh): ship without it, device builds bases first start
            t('[RED] pipeline archive: pso_offline.py failed; the app is built without one (DM_PSO_GPUS=none skips this step)')
            shutil.rmtree(pso, ignore_errors=True); pso = None
    elif gfx == 'nvn': t('no pipeline archive (' + (f'DM_PSO_GPUS={gpus}' if 'DM_PSO_GPUS' in env else 'the profile does not set pso_mtl4 on; DM_PSO_GPUS=g18p builds one')
                         + ('' if pairs_src.exists() else ', no shader_pairs.tsv') + ')')
    t('launcher: ' + py(DM / 'games/settings.py', game, patched, control, dmres / 'launcher.json', env=dict(env, GFXAPI=gfx)))
    try:   # packed language = launcher default when DM_LANG unsupported (build_ipa.sh)
        ld = next((x['default'] for x in json.loads((dmres / 'launcher.json').read_text(encoding='utf-8'))['settings'] if x['env'] == 'DM_LANG'), '')
        if ld and ld != lang: t(f'game language: the game has no {lang}; packing {ld}, its first'); lang = ld
    except (OSError, ValueError, KeyError): pass
    if env.get('DM_ENV_FILE'): shutil.copy2(env['DM_ENV_FILE'], dmres / 'env.txt')
    (dmres / 'font').mkdir()
    font = tc.std_font() or die('no standard font: set STD_FONT to a TTF with broad Unicode coverage')
    # all six shared fonts, unhinted cuts with distinct names (build_ipa.sh make_shared_fonts.py);
    # shipping only standard+nintendo_ext left types 1-4 sharing the standard name/glyphs
    py(DM / 'tools/make_shared_fonts.py', dmres / 'font', font, tc.letter_font() or die('no bold TTF for the button icons: set LETTER_FONT'))
    t(f'shared fonts: six stand-ins cut from {font}')
    try:
        from fontTools.ttLib import TTFont
        cmap = TTFont(str(dmres / 'font/standard.ttf'), fontNumber=0).getBestCmap() or {}
        if 0x3042 not in cmap: t('[RED] the standard shared font has no kana: set STD_FONT to a CJK-capable font (Arial Unicode / Yu Gothic)')
    except Exception: pass

    files, incs = host_sources(gen / 'profile')
    py(DM / 'gfx/tools/host_msl.py', '--sdk', 'iphoneos', '--min', tc.setting('ios_deployment', tc.IOS_DEPLOYMENT), gen / 'host_msl/host_msl_gen.h', *sorted((DM / 'gfx/msl').glob('*.metal')))
    files += [p.resolve() for p in sorted(list((IOS / 'Sources').glob('*.m')) + list((IOS / 'Sources').glob('*.mm')))] + [(WIN / 'ios/Launcher.m').resolve(), (WIN / 'ios/DataHelp.m').resolve(), (WIN / 'ios/GameMenuStub.m').resolve(), (WIN / 'ios/nxw_unzip.c').resolve(), es.resolve()]
    fws = frameworks(sdk, files)
    rt = compat_rt_needed(clang)
    if rt:
        rt.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([str(clang), '-target', f"arm64-apple-ios{tc.setting('ios_deployment', tc.IOS_DEPLOYMENT)}", '-isysroot', str(sdk), '-Os', '-c', str(WIN / 'ios/compat_rt.c'), '-o', str(rt)], capture_output=True, text=True)
        if r.returncode: print(r.stderr, file=sys.stderr); die('compat_rt.c')
    objs = compile_all(clang, sdk, files, incs, base / 'obj', [])
    link(clang, sdk, objs, fws, flags.split(), app / 'DmIOS')
    # The entitlements the app asks for, in an ad-hoc signature of its own (win/macho_sign.py): the player's signing tool keeps those its Apple ID allows. Increased Memory Limit
    # is free to enable on an App ID (SideInstaller does it), but SideStore installs only what the executable asks for: unsigned, it asked for nothing
    # On by default (NXW_ENTITLEMENTS=0 / --no-entitlements leaves the executable unsigned). Checked against rcodesign's own ad-hoc signature; SideStore with Increased Memory Limit
    # enabled for the App ID (SideInstaller) installs it On, and a signing tool that may not grant it drops it: the app opens either way
    if env.get('NXW_ENTITLEMENTS', '1') != '0' and env.get('DM_ENTITLEMENTS', 'default') != '':
      import macho_sign
      ents = plistlib.loads(Path(env['DM_ENTITLEMENTS']).read_bytes()) if env.get('DM_ENTITLEMENTS') else {'com.apple.developer.kernel.increased-memory-limit': True}
      t(f'entitlements asked for: {", ".join(ents)} (' + str(macho_sign.sign(str(app / 'DmIOS'), bundle_id, ents)) + '-byte ad-hoc signature)')
      # Read the signature back (build_ipa.sh's codesign -d check): the entitlement only reaches iOS if the signing
      # tool keeps what the executable asks for, and inside LiveContainer the limit is LiveContainer's own App ID's
      # (GetMoreRam + reinstall), which no guest IPA can grant itself. A copy of the plist rides in the bundle for
      # tools that take an entitlements file; iOS itself reads only the signature.
      if macho_sign.entitlements_of(str(app / 'DmIOS')) != ents: die('the executable signature does not carry the entitlements it was signed with')
      (app / 'DmIOS.entitlements').write_bytes(plistlib.dumps(ents, fmt=plistlib.FMT_XML))
      t('entitlements verified in the executable signature; DmIOS.entitlements copied into the bundle')

    icon = Path(env.get('DM_ICON') or romfs.parent / 'icon.jpg')
    icons = icon.exists() and make_icons(icon, app)
    if not icon.exists(): t(f'no app icon ({icon} not found): the home-screen icon stays blank')
    with open(app / 'Info.plist', 'wb') as f:
        commit = env.get('DM_COMMIT')
        if not commit:
            r = subprocess.run(['git', '-C', str(REPO), 'rev-parse', '--short=12', 'HEAD'], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                commit = r.stdout.strip()
                d = subprocess.run(['git', '-C', str(REPO), 'status', '--porcelain', '--untracked-files=no'], capture_output=True, text=True)
                if d.stdout.strip(): commit += '+dirty'
            elif (REPO / '.nxnative-commit').exists(): commit = (REPO / '.nxnative-commit').read_text().strip()
        prewarm = env.get('DM_PREWARM_UPLOAD_URL')
        if prewarm is None and (DM / 'services/prewarm-inbox/endpoint.txt').exists():
            prewarm = (DM / 'services/prewarm-inbox/endpoint.txt').read_text().strip()
        pl = info_plist(bundle_id, name, version, gp('app_category'), show_fps, lang, sdk_ver, sdk_build, icons,
                        title_id=game, chain=v if gfx == 'nvn' and not capture else None,
                        commit=commit or None, prewarm_url=prewarm if gfx == 'nvn' and prewarm else None)
        if env.get('DM_METAL_CAPTURE') == '1': pl['MetalCaptureEnabled'] = True; t('Metal frame capture: enabled (DM_METAL_CAPTURE=1)')   # the host's DM_GPU_CAPTURE switch
        sp = env.get('NXW_SPLIT_DATA', '')
        if sp and sp != '0':   # a split build: the import screen names the data folder and its size
            dsize = sum(n for d in (romfs, aoc if aoc and aoc.is_dir() else None) if d for _, _, n in list_files(d)) + (library_size(msl_ios / msldir) if gfx == 'nvn' and not capture else sum(n for _, _, n in list_files(msl_ios / msldir)) if msldir else 0)
            pl.update(data_help_plist(sp, env.get('DM_COPY_ROMFS', 'YES'), romfs, image, out_ipa.stem, dsize))
        elif env.get('DM_COPY_ROMFS') == 'NO':   # a separate build: the import screen asks for the RomFS image beside the IPA
            dsize = Path(romfs).stat().st_size if image else sum(n for _, _, n in list_files(romfs))
            pl.update(data_help_plist(sp, 'NO', romfs, image, out_ipa.stem, dsize))
        plistlib.dump(pl, f, fmt=plistlib.FMT_BINARY)
    (app / 'PkgInfo').write_bytes(b'APPL????')

    has_aoc = bool(aoc and aoc.is_dir() and any(aoc.iterdir()))
    if has_aoc: t('add-on content: ' + ' '.join(sorted(p.name for p in aoc.iterdir())))
    split = env.get('NXW_SPLIT_DATA', '')
    maps = [f'Payload/DmIOS.app={app}']
    if pso: maps.append(f'Payload/DmIOS.app/pso={pso}')
    # The pulling vertex libraries (<key>_bp) serve the hybrid pipelines and the runtime-enabled
    # Metal 4/prebuild: kept by default, always with an archive, omitted only on IOS_PULL=0 (build_ipa.sh)
    skip_bp = skip_pulling(env, pso)
    if split and split != '0':
        extras = [x for x in ('html', 'jit', 'romfs_programs') if (romfs.parent / x).is_dir()]
        if extras: die(f'--split-data does not pack {", ".join(extras)} beside the RomFS yet: build without --split-data')
        # Split build: the IPA holds only the app (small, quick to sign and install); the game files and shader libraries go to a data folder the player copies
        # into the app's Documents (dm/ios/Sources/main.m looks for <Documents>/romfs and <Documents>/<folder>/romfs, and takes msl/ and aoc/ beside it)
        data = Path(split) if split not in ('1', 'YES') else out_ipa.with_name(out_ipa.stem + '-data')
        parts = {'romfs': romfs, **({'aoc': aoc} if has_aoc else {})}
        if msldir:
            part, src = library_part(msl_ios / msldir, msldir, base / 'msl_subset', skip_bp) if gfx == 'nvn' and not capture else (f'msl/{msldir}', msl_ios / msldir)
            parts[part] = src
        split_data(data, parts,
                   f'game\t{game}\nbundle_id\t{bundle_id}\nversion\t{version}\nchain\t{v}\ngfx\t{gfx}\n', name, skip_suffix=('_bp.metallib',) if skip_bp else ())
    else:
        if msldir: maps.append(f'Payload/DmIOS.app/msl/{msldir}={msl_ios / msldir}')   # shaders stay in the IPA also when the game files are separate
        if gfx == 'nvn' and not capture and (((gd / 'gl_capture.tsv').stat().st_size if (gd / 'gl_capture.tsv').exists() else 0) or (msl_ios / 'gl/gl_shaders.metallib').exists() or (msl_ios / 'gl/gl_shaders.tsv').exists()):
            if not ((msl_ios / 'gl/gl_shaders.metallib').stat().st_size if (msl_ios / 'gl/gl_shaders.metallib').exists() else 0) or not ((msl_ios / 'gl/gl_shaders.tsv').stat().st_size if (msl_ios / 'gl/gl_shaders.tsv').exists() else 0):
                die(f'no complete supplemental GL shader library and table at {msl_ios}/gl')
            maps.append(f'Payload/DmIOS.app/msl/gl={msl_ios / "gl"}')
        if has_aoc: maps.append(f'Payload/DmIOS.app/aoc={aoc}')
        maps += romfs_maps(env.get('DM_COPY_ROMFS', 'YES'), romfs, image, base / 'romfs.id', game, version, env.get('PKG') or pkg)
        for extra in ('html', 'jit', 'romfs_programs'):   # beside the RomFS, as build_ipa.sh packs them
            if (romfs.parent / extra).is_dir(): maps.append(f'Payload/DmIOS.app/{extra}={romfs.parent / extra}'); t(f'{extra}: {romfs.parent / extra}')
    t('pack IPA (already-compressed game files stored, everything else deflated)')
    r = subprocess.run([sys.executable, str(IOS / 'tools/pack_ipa.py'), str(out_ipa), '--store', ':'.join(dict.fromkeys(gp('zip_store').split(':') + ['.img'])),   # msl b-<chain>.img is metallibs in a container: deflating it single-threaded buys nothing
                        '--exec', 'Payload/DmIOS.app/DmIOS', '--skip', 'Payload/DmIOS.app/msl', '--skip', 'Payload/DmIOS.app/aoc', '--skip', 'Payload/DmIOS.app/romfs', '--skip', 'Payload/DmIOS.app/romfs.img', '--skip', 'Payload/DmIOS.app/romfs.id',
                        '--skip', 'Payload/DmIOS.app/pso', '--skip', 'Payload/DmIOS.app/html', '--skip', 'Payload/DmIOS.app/jit', '--skip', 'Payload/DmIOS.app/romfs_programs', '--skip', 'Payload/DmIOS.app/_CodeSignature', '--skip', 'Payload/DmIOS.app/embedded.mobileprovision', *(['--skip-suffix', '_bp.metallib'] if skip_bp else []), *maps])
    if r.returncode: die('pack_ipa')
    sz = out_ipa.stat().st_size; t(f'done: {out_ipa} ({sz / 2**30:.1f} GB)' if sz >= 2**30 else f'done: {out_ipa} ({sz / 2**20:.1f} MB)')


if __name__ == '__main__':
    main()
