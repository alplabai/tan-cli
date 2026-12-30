# SPDX-License-Identifier: Apache-2.0
"""The routine that empties the caches of the M55-HE on the core itself (tan-cli#1750). Pure: data only.

A debugger needs one J-Link command for each of the 1024 lines, which took about 9 s. The core does it
in a loop. The source is below `WORDS`; `tests/core/test_ram_cache_routine.py` runs the words in a small
interpreter. The routine:

* starts at 0x0 with its own vector table, so that no exception reaches the old program: every vector
  leads to `trap`, an endless loop. It uses no stack and no other memory;
* reads the tag of every data cache line before and after the work and counts the valid ones;
* ends at a `bkpt`, which halts the core, with the results in R0 to R5.

Sources: Arm Cortex-M55 TRM (101051), "Cache maintenance operations", "Direct cache access", "MSCR" and
"CCSIDR"; Armv8-M Architecture Reference Manual (DDI 0553), "BKPT"."""
from __future__ import annotations

#: The ITCM of the core, as the core sees it. A TCM is never cached (Arm Cortex-M55 TRM).
BASE = 0x0
ENTRY, END = 0x40, 0x86  # the first instruction, and the `bkpt`
#: In R0 at the end.
DONE = 0x7A17501C

_TRAP = 0x89
WORDS = (
    0x00000000, 0x00000041, *(_TRAP,) * 14,
    0x4E1B4F1A, 0xF8C72000, 0xF3BF0084, 0xF3BF8F4F, 0xF0008F6F, 0x4613F81A, 0x71E0F641, 0x1274F8C7,
    0x4180F111, 0x3920D3FA, 0xF3BFD5F8, 0xF8C78F4F, 0xF3BF0250, 0xF3BF8F4F, 0xF0008F6F, 0x6834F806,
    0x5080F8D7, 0xBE00480B, 0x2200E7FE, 0x71E0F641, 0x1210F8C6, 0x4200F8D6, 0x5480F3C4, 0xF1114422,
    0xD3F54180, 0xD5F33920, 0x00004770, 0xE000ED00, 0xE001E000, DONE,
)
IMAGE = b"".join(word.to_bytes(4, "little") for word in WORDS)

# GNU as, `.arch armv8.1-m.main`, `.thumb`, `.syntax unified`:
#
#         .word   0, start+1
#         .rept   14
#         .word   trap+1
#         .endr
# start:  ldr     r7, =0xE000ED00       @ System Control Block
#         ldr     r6, =0xE001E000       @ MSCR
#         movs    r0, #0
#         str     r0, [r7, #0x84]       @ CSSELR: the L1 data cache
#         dsb
#         isb
#         bl      count
#         mov     r3, r2                @ R3: valid lines before
#         movw    r1, #0x1FE0           @ set 255, way 0
# 1:      str     r1, [r7, #0x274]      @ DCCISW: clean and invalidate one line
#         adds    r1, r1, #0x40000000   @ next way; carry after the fourth
#         bcc     1b
#         subs    r1, r1, #32           @ next set
#         bpl     1b
#         dsb
#         str     r0, [r7, #0x250]      @ ICIALLU: the whole instruction cache
#         dsb
#         isb
#         bl      count                 @ R2: valid lines after
#         ldr     r4, [r6]              @ R4: MSCR
#         ldr     r5, [r7, #0x80]       @ R5: CCSIDR
#         ldr     r0, =0x7A17501C       @ R0: the end was reached
#         bkpt    #0
# trap:   b       trap
# count:  movs    r2, #0
#         movw    r1, #0x1FE0
# 2:      str     r1, [r6, #0x210]      @ DCADCLR: the tag of this line
#         ldr     r4, [r6, #0x200]      @ DCADCRR: bit 22 is the valid bit
#         ubfx    r4, r4, #22, #1
#         add     r2, r2, r4
#         adds    r1, r1, #0x40000000
#         bcc     2b
#         subs    r1, r1, #32
#         bpl     2b
#         bx      lr
#         .ltorg
