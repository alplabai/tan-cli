# SPDX-License-Identifier: Apache-2.0
"""The routine that empties the caches of the M55-HE on the core itself (tan-cli#1750). Pure: data only.

A debugger needs one J-Link command for each of the 1024 lines, which took about 9 s. The core does it
in a loop. The source is below `WORDS`; `tests/core/test_ram_cache_routine.py` runs the words in a small
interpreter. The routine:

* starts at 0x0 with its own vector table, so that no exception reaches the old program: every vector
  leads to `trap`, an endless loop. It uses no stack and no other memory;
* reads the tag of every data cache line before and after the work and counts the valid ones;
* writes `DONE` into the word at `RESULT` only when no line is valid, the caches are active and their
  size is the expected one. J-Link compares that word before it loads the image;
* ends at a `bkpt`, which halts the core, with the values in R0 to R5 for the message.

Sources: Arm Cortex-M55 TRM (101051), "Cache maintenance operations", "Direct cache access", "MSCR" and
"CCSIDR"; Armv8-M Architecture Reference Manual (DDI 0553), "BKPT"."""
from __future__ import annotations

#: The ITCM of the core, as the core sees it. A TCM is never cached (Arm Cortex-M55 TRM).
BASE = 0x0
ENTRY, END = 0x40, 0xA4  # the first instruction, and the `bkpt`
#: In R0 at the end, and in the word at `RESULT` when all is good. That word is 0 before.
DONE, RESULT = 0x7A17501C, 0xD8

_TRAP = 0xA7
WORDS = (
    0x00000000, 0x00000041, *(_TRAP,) * 14,
    0x4E224F21, 0xF8C72000, 0xF3BF0084, 0xF3BF8F4F, 0xF0008F6F, 0x4613F829, 0x71E0F641, 0x1274F8C7,
    0x4180F111, 0x3920D3FA, 0xF3BFD5F8, 0xF8C78F4F, 0xF3BF0250, 0xF3BF8F4F, 0xF0008F6F, 0x6834F815,
    0x5080F8D7, 0xB95A4812, 0x310CF404, 0x5F40F5B1, 0xF025D106, 0x4F0F4170, 0xD10142B9, 0x6038A70E,
    0x8F4FF3BF, 0xE7FEBE00, 0xF6412200, 0xF8C671E0, 0xF8D61210, 0xF3C44200, 0x44225480, 0x4180F111,
    0x3920D3F5, 0x4770D5F3, 0xE000ED00, 0xE001E000, DONE, 0x001FE019, 0x00000000,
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
#         cbnz    r2, end
#         and     r1, r4, #0x23000      @ CPWRDN, ICACTIVE, DCACTIVE
#         cmp     r1, #0x3000
#         bne     end
#         bic     r1, r5, #0xF0000000
#         ldr     r7, =0x001FE019       @ 256 sets, 4 ways, 32 bytes per line
#         cmp     r1, r7
#         bne     end
#         adr     r7, result
#         str     r0, [r7]
# end:    dsb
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
# result: .word   0
