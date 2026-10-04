"""Read import names from pinned PE binaries without executing them."""
from pathlib import Path
import struct

def imports(path: Path) -> set[str]:
    data=path.read_bytes()
    def u16(pos): return struct.unpack_from('<H',data,pos)[0]
    def u32(pos): return struct.unpack_from('<I',data,pos)[0]
    if data[:2]!=b'MZ': raise ValueError('Expected PE image')
    pe=u32(0x3c)
    if data[pe:pe+4]!=b'PE\0\0' or u16(pe+4)!=0x8664: raise ValueError('Expected x64 PE')
    count=u16(pe+6);optional=pe+24;size=u16(pe+20)
    if u16(optional)!=0x20b: raise ValueError('Expected PE32+')
    directories=optional+112
    sections=[]
    for index in range(count):
        pos=optional+size+40*index
        sections.append((u32(pos+12),max(u32(pos+8),u32(pos+16)),u32(pos+20)))
    def offset(rva):
        for base,length,raw in sections:
            if base<=rva<base+length: return raw+rva-base
        raise ValueError('Invalid PE RVA')
    def name(rva):
        pos=offset(rva);end=data.index(b'\0',pos,pos+256)
        return data[pos:end].decode('ascii').lower()
    result=set()
    rva=u32(directories+8)
    if rva:
        pos=offset(rva)
        for _ in range(1000):
            record=struct.unpack_from('<5I',data,pos)
            if not any(record): break
            result.add(name(record[3]));pos+=20
        else: raise ValueError('Too many imports')
    rva=u32(directories+13*8)
    if rva:
        pos=offset(rva)
        for _ in range(1000):
            record=struct.unpack_from('<8I',data,pos)
            if not any(record): break
            if not record[0]&1: raise ValueError('Unexpected VA delay import')
            result.add(name(record[1]));pos+=32
        else: raise ValueError('Too many delay imports')
    return result

def closure(directory: Path) -> list[Path]:
    available={p.name.lower():p for p in directory.glob('*.dll')}
    pending=[directory/'tesseract.exe'];seen=set();result=[]
    while pending:
        item=pending.pop()
        if item.name.lower() in seen: continue
        seen.add(item.name.lower());result.append(item)
        for name in sorted(imports(item)):
            if name in available: pending.append(available[name])
            elif not (name.startswith(('api-ms-win-','ext-ms-win-')) or name in {
                'kernel32.dll','user32.dll','advapi32.dll','shell32.dll','ole32.dll','oleaut32.dll',
                'ws2_32.dll','crypt32.dll','bcrypt.dll','secur32.dll','ntdll.dll','msvcrt.dll',
                'gdi32.dll','comdlg32.dll','shlwapi.dll','winmm.dll','version.dll','iphlpapi.dll',
                'normaliz.dll','userenv.dll','wldap32.dll','comctl32.dll','usp10.dll','imm32.dll',
                'dnsapi.dll','ncrypt.dll','winhttp.dll','dwrite.dll','ucrtbase.dll','d3d11.dll','dxgi.dll',
            }): raise ValueError('Missing non-system dependency: '+name)
    return sorted(result,key=lambda p:p.name.lower())
