# Notices (the packer in this folder)

`blz.py` is under GPL-3.0-or-later. Two of its functions come from the work of others:

- `unpack_reference` follows `blz.c`, Copyright (C) 2011 CUE, GPL-3.0-or-later (from Project_CTR's makerom).
- `unpack_in_place` is a port of `lzss_decompress` in Luma3DS v13.4, `sysmodules/loader`
  (https://github.com/LumaTeam/Luma3DS), which carries this licence:

```
The MIT License (MIT)

Copyright (c) 2016 Yifan Lu
Copyright (c) 2016-2020 AuroraWright, TuxSH

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

The notice stands here and not in `blz.py` because that file's bytes are part of the frozen key of the update build
(`rosalina-mcp/tools/frozen_key.py`).
