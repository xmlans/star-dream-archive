"""Opt-in component checks without exposing an HTTP port.

Needs the frontend dependencies installed, and SD_TEST_CRAWLER_IMAGE set to the
ID of a locally inspected image. Transpile the workspace portal with TypeScript
and test it in the isolated crawler browser.
"""

import base64
import json
import os
import re
import subprocess
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend"


def docker(role, executable):
    image = os.environ[f"SD_TEST_{role}_IMAGE"]
    assert re.fullmatch("sha256:[0-9a-f]{64}", image)
    return [
        "docker",
        "--context",
        "desktop-linux",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--security-opt",
        "no-new-privileges:true",
        "-i",
        "--entrypoint",
        executable,
        image,
    ]


def lit_modules():
    # The release builds of the packages pinned in the workspace lock file.
    modules = {}
    root = FRONT / "node_modules"
    for package in (
        "lit-html",
        "lit-element",
        "@lit/reactive-element",
        "@lit/localize",
    ):
        for path in (root / package).rglob("*.js"):
            name = path.relative_to(root).as_posix()
            if not re.search(r"/(development|node|node_modules|src)/", name):
                modules["/" + name] = path.read_text(encoding="utf-8")
    modules["/decorators.js"] = "\n".join(
        f'export * from "/@lit/reactive-element/decorators/{name}.js";'
        for name in ("custom-element", "state", "property", "query")
    )
    modules["/localize.js"] = "\n".join(
        f'export * from "/@lit/localize/{name}.js";'
        for name in (
            "internal/str-tag",
            "internal/localized-decorator",
            "init/install",
            "init/runtime",
        )
    )
    # Supply only the rendering base, before branding has loaded.
    modules["/base.js"] = (
        'import {LitElement} from "lit";'
        "export class BtrixElement extends LitElement { appState = {}; }"
    )
    return modules


def portal_modules():
    modules = lit_modules()
    files = [
        "pages/sd-portal",
        "features/sd/portal-design",
        "features/sd/portal-guide",
        "features/sd/site-download",
        "features/collections/collection-thumbnail",
        "features/sd/portal-helpers",
        "features/sd/branding-helpers",
        "features/sd/audio-player",
        "features/sd/media-progress",
        "features/sd/external-links-list",
        "features/sd/external-links-editor",
    ]
    compiler = """
    const ts=require("typescript"),fs=require("node:fs");
    const result = {};
    for(const name of process.argv.slice(1)) {
      const fileName="src/"+name+".ts";
      const compiled=ts.transpileModule(fs.readFileSync(fileName,"utf8"),{
        fileName,reportDiagnostics:true,compilerOptions:{
          module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2021,
          experimentalDecorators:true,useDefineForClassFields:false
        }
      });
      if(compiled.diagnostics.length) throw Error(compiled.diagnostics[0].messageText);
      result["/"+name]=compiled.outputText;
    }
    console.log(JSON.stringify(result));
    """
    modules.update(
        json.loads(
            subprocess.check_output(
                ["node", "-e", compiler, *files], cwd=FRONT, timeout=10
            )
        )
    )
    for asset in (FRONT / "src/assets/images/thumbnails").glob("thumbnail-*.avif"):
        encoded = base64.b64encode(asset.read_bytes()).decode("ascii")
        modules["/thumbnails/" + asset.name] = (
            f'export default "data:image/avif;base64,{encoded}";'
        )
    xml = ElementTree.parse(FRONT / "xliff/zh-Hans.xlf")
    # Literal templates only. The Node locale suite covers placeholder IDs.
    translations = {}
    for unit in xml.iterfind(".//{*}trans-unit"):
        target = unit.find("{*}target")
        if target is not None and not len(target) and target.text:
            translations[unit.attrib["id"]] = target.text
    modules["/zh.js"] = "export const templates=" + json.dumps(translations) + ";"
    return modules


def test_portal_browser():
    modules = portal_modules()
    script = Path(__file__).with_name("portal_browser.cjs").read_text(encoding="utf-8")
    run = subprocess.run(
        [*docker("CRAWLER", "node"), "-e", script],
        input=json.dumps(modules).encode(),
        capture_output=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr.decode()[-2000:]
