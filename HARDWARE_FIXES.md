# CHIP-KNN-643: Ultra96v2 Hardware Execution & Synthesis Fixes

This document summarizes the root causes and toolchain/RTL fixes implemented to achieve bit-exact (`Delta = 0`) hardware execution of the TAPA-based KNN accelerator (`sweep_D16_PE1`) on the Ultra96v2 (Vitis 2023.2).

---

## 1. Root Causes Identified

1. **AXI-Lite Control Interface Split (`control` vs. `control_r`)**
   - Vitis HLS 2023.2 split the top-level `Knn` AXI-Lite slave interface into a 4-bit `s_axi_control` bundle (`AP_CTRL` only) and a separate 6-bit `s_axi_control_r` bundle (pointer arguments).
   - This caused register address truncation/aliasing and null-pointer DMA launches when XRT programmed the kernel arguments.

2. **Shadowed C-Simulation `hls_stream.h` Header**
   - During task synthesis, `-I.tapa/usr/include` (and later `-I$XILINX_HLS/include`) took precedence over Xilinx's synthesis header directory (`$XILINX_HLS/common/technology/autopilot`).
   - Including the C-simulation `hls_stream.h` reduced `hls::stream` to a plain scalar under `__SYNTHESIS__` and hardcoded `empty()` to `true`.
   - As a result, Vitis HLS ignored every `#pragma HLS interface ap_fifo` (`WARNING: [HLS 214-322]`) and optimized `load_KNN` down to a collapsed 2-FF / 14-LUT FSM.

3. **Missing Physical Base-Address Offset in `async_mmap` Tasks**
   - TAPA's `async_mmap.v` and `detect_burst.v` forward 64-bit physical byte addresses directly to `m_axi_ARADDR`/`m_axi_AWADDR` without adding a base address internally.
   - Because `load_KNN` and `krnl_singlePE_Write_Outputs` emit relative byte offsets (`addr * sizeof(...)`), the task wrappers must add the 64-bit `<pname>_read_addr_offset` / `<pname>_write_addr_offset` ports driven by `s_axi_control`.

4. **AXI Write-Response Drain Race in `krnl_singlePE_Write_Outputs`**
   - `krnl_singlePE_Write_Outputs` could assert `ap_done` before `detect_burst` flushed the final AXI write transactions and received all `BVALID` responses.

5. **Wrapped Task RTL Overwritten During Separate `tapac` Link Step**
   - Invoking `tapac --generate-top-rtl --pack-xo` separately from `--run-hls` caused `tapa` to re-run `synth` automatically, overwriting the wrapped task tarballs (`tar/*.tar`) with raw HLS Verilog missing the `_peek_*` and `*_offset` ports required by `module.py` and `async_mmap.py`.

---

## 2. Summary of Changes

### `scripts/clean_graph_cflags.py`
- **Prioritized Vitis HLS synthesis headers:** Placed `-I$XILINX_HLS/common/technology/autopilot` first in `cflags` (ahead of `$XILINX_HLS/include` and `.tapa/usr/include`) so Vitis HLS synthesizes genuine `ap_fifo` hardware interfaces.
- **Unified AXI-Lite control bundle:** Bound all top-level `Knn` pointer arguments (`in_*`, `final_out`) and `return` to `#pragma HLS interface s_axilite ... bundle=control`, eliminating `Knn_control_r_s_axi.v` and producing a single 6-bit `Knn_control_s_axi.v` (`ADDR_AP_CTRL=0x00`, `ADDR_IN_0_DATA_0=0x10`, `ADDR_FINAL_OUT_DATA_0=0x1c`).
- **Added AXI write-response drain loop:** Patched `krnl_singlePE_Write_Outputs` to initialize `i_resp_output = 0` and drain `output_knn.write_resp` until `i_resp_output >= 2 * TOP` before asserting `ap_done`.

### `scripts/patch_task_rtl.py`
- **Replaced stub wrapper with strict pass-through wrapper:** Wired all genuine Vitis HLS `ap_fifo` handshakes (`_din`/`_full_n`/`_write` and `_dout`/`_empty_n`/`_read`) directly between the wrapper and `<task>_inner`, adding only the unused `_peek_*` ports required by TAPA's linker.
- **Injected 64-bit DMA base-address adders:** Exposed `<pname>_read_addr_offset` and `<pname>_write_addr_offset` ports and added them to `inner_<pname>_read_addr_din` / `inner_<pname>_write_addr_din` so `async_mmap` targets the actual XRT physical buffer addresses (`bo_in`, `bo_out`).
- **Added fail-fast port checks:** Raises a `RuntimeError` if any expected `ap_fifo` port is missing from the synthesized HLS RTL.

### Local Environment (`tapa-venv` on `ece025`)
- **Prevented `link` from overwriting wrapped tarballs:** Patched `tapa/core.py` in `tapa-venv` so `run_hls` skips tasks whose `.tar` archive already contains `hdl/<task>_inner.v`.
- **Platform path:** Configured `XPFM` and `PLATFORM_REPO_PATHS` to point to the 2023.2 `u96v2_sbc_base_2023_2/export/...` platform.

---

## 3. Verification Results (`sweep_D16_PE1` on Ultra96v2)

### Synthesis & Packaging Checks
- **Zero `HLS 214-322` warnings** across all task synthesis logs.
- **`load_KNN_inner.v`:** Synthesized to **403 FFs / 584 LUTs** (`HLS_SYN_LAT = 524302`), confirming real memory-load hardware.
- **`knn.xo`:** Confirmed single 6-bit `Knn_control_s_axi.v` (no `control_r`), all `*_inner.v` modules packed, and `_offset` adders wired in `Knn.v`, `load_KNN.v`, and `krnl_singlePE_Write_Outputs.v`.

### On-Board Hardware Run (`knn_arm2`)
- **Kernel Status:** `COMPLETED` (`state=4`), `AP_CTRL=0x00000004` (idle)
- **Software Reference Time:** `0.84829 s`
- **FPGA Kernel Time:** `0.00325978 s` (~260x kernel speedup over CPU)
- **Total Elapsed Time (H2D + Kernel + D2H):** `0.218705 s`
- **Accuracy:** `Delta = 0` on all 10 top-$K$ neighbors (`PASSED`)