# Offline OCR components

The application uses the unmodified Tesseract 5.5.0.20241111 Windows binary published at the upstream Tesseract release URL. The installer and the rus/eng tessdata_best models (commit e12c65a91594) are pinned by SHA256 in `ci/stage_ocr_runtime.py`. Only the recursive PE import closure is copied; training tools, unrelated graphics libraries and ICU are excluded. No system installation or registry change is performed during staging.

`SOURCES.json` records the URLs and SHA256 values of the included license texts. The build also includes the Tesseract distribution's own Apache license and AUTHORS. The installed runtime's `SHA256SUMS.json` identifies every staged binary, model and notice. Python/PDFium/Pillow notices remain in the complete PyInstaller `_internal` distribution.

| Runtime component | Included notice / upstream source |
| --- | --- |
| Tesseract / rus, eng models | Apache-2.0; [Tesseract](https://github.com/tesseract-ocr/tesseract), [models](https://github.com/tesseract-ocr/tessdata_best) |
| Leptonica | Leptonica.txt; [source](https://github.com/DanBloomberg/leptonica) |
| libarchive, libb2, Brotli, bzip2, OpenSSL, curl | Corresponding named text files in this directory |
| libdeflate, Expat, giflib, libjpeg-turbo, Lerc, lz4 | Corresponding named text files in this directory |
| liblzma / xz, OpenJPEG, libpng, libpsl, libssh2, libtiff, libwebp, zstd, zlib | Corresponding named text files in this directory |
| libgcc, libstdc++ | GPL-3.0.txt and GCC-runtime-exception.txt; [GCC source](https://gcc.gnu.org/releases.html) |
| libwinpthread | winpthreads.txt; [mingw-w64 source](https://www.mingw-w64.org/) |
| libiconv | LGPL-2.1.txt; [source releases](https://ftp.gnu.org/pub/gnu/libiconv/) |
| libintl / gettext | LGPL-2.1.txt; [source releases](https://ftp.gnu.org/pub/gnu/gettext/) |
| libidn2, libunistring | LGPL-3.0.txt + GPL-3.0.txt; [libidn source](https://ftp.gnu.org/pub/gnu/libidn/), [libunistring source](https://ftp.gnu.org/pub/gnu/libunistring/) |
| libjbig | GPL-2.0.txt; [JBIG-KIT source](https://www.cl.cam.ac.uk/~mgk25/jbigkit/) |

These notices identify third-party software and retain its licenses; they do not change the application license or grant additional rights. The upstream installer is unmodified; source and build information for its bundled dependencies are maintained by [UB Mannheim](https://github.com/UB-Mannheim/tesseract) and [MSYS2](https://github.com/msys2/MINGW-packages). Binary provenance is pinned independently of the license reference versions.
