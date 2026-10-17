"""Stage pinned offline x64 OCR runtime, without installing system software."""
from pathlib import Path
import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import urllib.request
from pe_dependencies import closure

RELEASE='https://github.com/tesseract-ocr/tesseract/releases/download/5.5.0/'
SETUP='tesseract-ocr-w64-setup-5.5.0.20241111.exe'
SETUP_SHA='f3fc4236425b690c8be756f35793f77394ee004be0a6460a440c754d892f68bc'
MODELS='https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/e12c65a915945e4c28e237a9b52bc4a8f39a0cec/'
MODEL_SHA={'eng':'8280aed0782fe27257a68ea10fe7ef324ca0f8d85bd2fd145d1c2b560bcb66ba',
           'rus':'b617eb6830ffabaaa795dd87ea7fd251adfe9cf0efe05eb9a2e8128b7728d6b6'}

def digest(path): return hashlib.sha256(path.read_bytes()).hexdigest()

def download(url, target, expected):
    if not target.is_file() or digest(target)!=expected:
        with urllib.request.urlopen(url,timeout=60) as source, target.open('wb') as output:
            shutil.copyfileobj(source,output)
    if digest(target)!=expected: raise RuntimeError('OCR asset SHA256 mismatch')

def stage(target:Path, extracted:Path|None=None, models:Path|None=None):
    target=target.resolve();target.mkdir(parents=True,exist_ok=True)
    if any(target.iterdir()): raise RuntimeError('OCR staging destination must be empty')
    with tempfile.TemporaryDirectory(prefix='neitra-ocr-build-') as temp:
        cache=Path(temp)
        if extracted is None:
            setup=cache/SETUP;download(RELEASE+SETUP,setup,SETUP_SHA)
            extractor=shutil.which('7z') or 'C:/Program Files/7-Zip/7z.exe'
            if not Path(extractor).is_file(): raise RuntimeError('7-Zip is required on the build runner')
            extracted=cache/'extracted'
            subprocess.run([str(extractor),'x',str(setup),'-o'+str(extracted),'-y'],capture_output=True,check=True,timeout=120)
        for path in closure(extracted): shutil.copy2(path,target/path.name)
        tessdata=target/'tessdata';tessdata.mkdir()
        for language,sha in MODEL_SHA.items():
            output=tessdata/(language+'.traineddata')
            if models is None: download(MODELS+language+'.traineddata',output,sha)
            else:
                shutil.copy2(models/(language+'.traineddata'),output)
                if digest(output)!=sha: raise RuntimeError('OCR model SHA256 mismatch')
        notices=target/'notices';notices.mkdir()
        shutil.copy2(extracted/'doc'/'LICENSE',notices/'Tesseract-Apache-2.0.txt')
        shutil.copy2(extracted/'doc'/'AUTHORS',notices/'Tesseract-AUTHORS.txt')
        source=Path(__file__).resolve().parents[1]/'docs'/'licenses'/'ocr'
        if not source.is_dir(): raise RuntimeError('OCR third-party notices are required')
        licenses=json.loads((source/'SOURCES.json').read_text(encoding='utf-8'))
        if not licenses or any('sha256' not in entry or digest(source/name)!=entry['sha256'] for name,entry in licenses.items()):
            raise RuntimeError('OCR third-party license inventory is incomplete')
        shutil.copytree(source,notices,dirs_exist_ok=True)
        inventory={p.relative_to(target).as_posix():digest(p) for p in sorted(target.rglob('*')) if p.is_file()}
        (target/'SHA256SUMS.json').write_text(json.dumps(inventory,sort_keys=True,indent=2)+'\n',encoding='utf-8')
        result=subprocess.run([str(target/'tesseract.exe'),'--version'],capture_output=True,check=True,timeout=15)
        if b'tesseract v5.5.0.20241111' not in result.stdout+result.stderr: raise RuntimeError('Unexpected OCR runtime version')
        result=subprocess.run([str(target/'tesseract.exe'),'--tessdata-dir',str(tessdata),'--list-langs'],capture_output=True,check=True,timeout=15)
        if not all(name.encode() in result.stdout for name in ('eng','rus')): raise RuntimeError('OCR languages missing')
    print('Pinned offline OCR runtime staged and verified')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target',type=Path)
    parser.add_argument('--extracted',type=Path)
    parser.add_argument('--models',type=Path)
    args=parser.parse_args();stage(args.target,args.extracted,args.models)
