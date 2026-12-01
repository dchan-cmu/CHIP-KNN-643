#!/usr/bin/env python3
"""
patch_task_rtl.py: Thin TAPA pass-through wrapper for real Vitis HLS ap_fifo task RTL.
- Preserves all genuine Vitis HLS ap_fifo handshakes (_din/_full_n/_write, _dout/_empty_n/_read).
- Adds the 64-bit base address (<pname>_offset) to async_mmap read_addr_din / write_addr_din.
- Adds only the unused _peek_* ports required by TAPA's link step (module.py).
- Fails loudly if any expected real ap_fifo port is missing from the synthesized HLS RTL.
"""

import os, sys, json, tarfile, re, shutil


def parse_port_info(verilog_text):
    """Return dict: port_name -> (direction, width_int)."""
    info = {}
    pat = re.compile(r"^\s*(input|output|inout)\s+(?:wire\s+|reg\s+)?(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*)?(\w+)\s*;", re.MULTILINE)
    for m in pat.finditer(verilog_text):
        direction = m.group(1)
        msb, lsb = m.group(2), m.group(3)
        name = m.group(4)
        width = (int(msb) - int(lsb) + 1) if msb is not None else 1
        info[name] = (direction, width)
    return info


def find_inner_port(inner_ports, base, suffix):
    for infix in ("", "_V", "_r", "_s"):
        cand = f"{base}{infix}{suffix}"
        if cand in inner_ports:
            return cand
    return None


def require_inner_port(task_name, inner_ports, base, suffix):
    found = find_inner_port(inner_ports, base, suffix)
    if found is None:
        raise RuntimeError(
            f"[patch_task_rtl] FATAL: {task_name}_inner is missing real ap_fifo port "
            f"'{base}{suffix}'. Check HLS logs for hls_stream.h shadowing or ap_fifo warnings.\n"
            f"Available ports: {inner_ports}"
        )
    return found


def patch_tasks(work_dir, graph_json_path):
    if not os.path.isfile(graph_json_path):
        raise FileNotFoundError(f"[patch_task_rtl] graph.json not found at {graph_json_path}")

    with open(graph_json_path, "r") as f:
        graph = json.load(f)

    tasks = graph.get("tasks", {})
    hdl_dir = os.path.join(work_dir, "hdl")
    tar_dir = os.path.join(work_dir, "tar")
    os.makedirs(hdl_dir, exist_ok=True)

    for task_name, task_info in tasks.items():
        if task_name == graph.get("top"):
            continue

        tar_path = os.path.join(tar_dir, f"{task_name}.tar")
        hdl_path = os.path.join(hdl_dir, f"{task_name}.v")
        inner_hdl_path = os.path.join(hdl_dir, f"{task_name}_inner.v")

        if os.path.isfile(tar_path) and not os.path.isfile(hdl_path):
            with tarfile.open(tar_path, "r") as tf:
                try:
                    tf.extract(f"hdl/{task_name}.v", path=work_dir)
                except KeyError:
                    pass

        if not os.path.isfile(hdl_path) and not os.path.isfile(inner_hdl_path):
            raise FileNotFoundError(f"[patch_task_rtl] HDL file {hdl_path} not found")

        if os.path.isfile(inner_hdl_path):
            with open(inner_hdl_path, "r") as f:
                orig_hdl = re.sub(
                    rf"\bmodule\s+{re.escape(task_name)}_inner\b",
                    f"module {task_name}",
                    f.read(),
                    count=1,
                )
        else:
            with open(hdl_path, "r") as f:
                orig_hdl = f.read()

        m = re.search(rf"module\s+{re.escape(task_name)}\s*\((.*?)\);", orig_hdl, re.DOTALL)
        if not m:
            raise RuntimeError(f"[patch_task_rtl] Could not parse module header for {task_name}")

        inner_port_list = [p.strip() for p in m.group(1).split(",") if p.strip()]
        inner_port_info = parse_port_info(orig_hdl)
        new_inner_hdl = re.sub(
            rf"\bmodule\s+{re.escape(task_name)}\b",
            f"module {task_name}_inner",
            orig_hdl,
            count=1,
        )

        ports = task_info.get("ports", [])
        print(f"[patch_task_rtl] Pass-through wrapping {task_name} ({len(ports)} task ports)...")

        wrapper_ports = ["ap_clk", "ap_rst_n", "ap_start", "ap_done", "ap_idle", "ap_ready"]
        wrapper_port_decls = [
            "input   ap_clk;",
            "input   ap_rst_n;",
            "input   ap_start;",
            "output  ap_done;",
            "output  ap_idle;",
            "output  ap_ready;",
        ]
        wrapper_logic = []
        inner_connections = {
            "ap_clk": "ap_clk",
            "ap_rst_n": "ap_rst_n",
            "ap_start": "ap_start",
            "ap_done": "ap_done",
            "ap_idle": "ap_idle",
            "ap_ready": "ap_ready",
        }

        for p in ports:
            pname = p.get("name")
            pcat = p.get("cat")
            pw = p.get("width", 32)

            if pcat == "scalar":
                actual_w = inner_port_info.get(pname, ("input", pw))[1]
                w_str = f"[{actual_w-1}:0] " if actual_w > 1 else ""
                wrapper_ports.append(pname)
                wrapper_port_decls.append(f"input  {w_str}{pname};")
                if pname in inner_port_list:
                    inner_connections[pname] = pname

            elif pcat == "istream":
                in_dout = require_inner_port(task_name, inner_port_list, pname, "_dout")
                in_empty_n = require_inner_port(task_name, inner_port_list, pname, "_empty_n")
                in_read = require_inner_port(task_name, inner_port_list, pname, "_read")
                actual_w = inner_port_info.get(in_dout, ("input", pw))[1]
                w_str = f"[{actual_w-1}:0] " if actual_w > 1 else ""

                dout_name = f"{pname}_dout"
                empty_n_name = f"{pname}_empty_n"
                read_name = f"{pname}_read"
                peek_dout_name = f"{pname}_peek_dout"
                peek_empty_n_name = f"{pname}_peek_empty_n"
                peek_read_name = f"{pname}_peek_read"

                wrapper_ports.extend([
                    dout_name, empty_n_name, read_name,
                    peek_dout_name, peek_empty_n_name, peek_read_name,
                ])
                wrapper_port_decls.extend([
                    f"input  {w_str}{dout_name};",
                    f"input   {empty_n_name};",
                    f"output  {read_name};",
                    f"input  {w_str}{peek_dout_name};",
                    f"input   {peek_empty_n_name};",
                    f"output  {peek_read_name};",
                ])

                inner_connections[in_dout] = dout_name
                inner_connections[in_empty_n] = empty_n_name
                inner_connections[in_read] = read_name
                wrapper_logic.append(f"assign {peek_read_name} = 1'b0;")

            elif pcat == "ostream":
                in_din = require_inner_port(task_name, inner_port_list, pname, "_din")
                in_full_n = require_inner_port(task_name, inner_port_list, pname, "_full_n")
                in_write = require_inner_port(task_name, inner_port_list, pname, "_write")
                actual_w = inner_port_info.get(in_din, ("output", pw))[1]
                w_str = f"[{actual_w-1}:0] " if actual_w > 1 else ""

                din_name = f"{pname}_din"
                full_n_name = f"{pname}_full_n"
                write_name = f"{pname}_write"

                wrapper_ports.extend([din_name, full_n_name, write_name])
                wrapper_port_decls.extend([
                    f"output {w_str}{din_name};",
                    f"input   {full_n_name};",
                    f"output  {write_name};",
                ])

                inner_connections[in_din] = din_name
                inner_connections[in_full_n] = full_n_name
                inner_connections[in_write] = write_name

            elif pcat == "async_mmap":
                in_r_addr_din = find_inner_port(inner_port_list, f"{pname}_read_addr", "_din")
                in_w_addr_din = find_inner_port(inner_port_list, f"{pname}_write_addr", "_din")
                is_reader = in_r_addr_din is not None
                is_writer = in_w_addr_din is not None
                if not is_reader and not is_writer:
                    raise RuntimeError(
                        f"[patch_task_rtl] FATAL: {task_name}_inner has neither real read_addr_din "
                        f"nor write_addr_din for async_mmap '{pname}'. Ports: {inner_port_list}"
                    )

                r_offset_name = f"{pname}_read_addr_offset"
                w_offset_name = f"{pname}_write_addr_offset"
                wrapper_ports.extend([r_offset_name, w_offset_name])
                wrapper_port_decls.extend([
                    f"input  [63:0] {r_offset_name};",
                    f"input  [63:0] {w_offset_name};",
                ])

                if is_reader:
                    in_r_addr_full_n = require_inner_port(task_name, inner_port_list, f"{pname}_read_addr", "_full_n")
                    in_r_addr_write = require_inner_port(task_name, inner_port_list, f"{pname}_read_addr", "_write")
                    in_r_data_dout = require_inner_port(task_name, inner_port_list, f"{pname}_read_data", "_dout")
                    in_r_data_empty_n = require_inner_port(task_name, inner_port_list, f"{pname}_read_data", "_empty_n")
                    in_r_data_read = require_inner_port(task_name, inner_port_list, f"{pname}_read_data", "_read")

                    data_w = inner_port_info.get(in_r_data_dout, ("input", pw))[1]
                    dw_str = f"[{data_w-1}:0] " if data_w > 1 else ""

                    r_addr_din = f"{pname}_read_addr_din"
                    r_addr_full_n = f"{pname}_read_addr_full_n"
                    r_addr_write = f"{pname}_read_addr_write"
                    r_data_dout = f"{pname}_read_data_dout"
                    r_data_empty_n = f"{pname}_read_data_empty_n"
                    r_data_read = f"{pname}_read_data_read"
                    r_data_peek_dout = f"{pname}_read_data_peek_dout"
                    r_data_peek_empty_n = f"{pname}_read_data_peek_empty_n"
                    r_data_peek_read = f"{pname}_read_data_peek_read"

                    wrapper_ports.extend([
                        r_addr_din, r_addr_full_n, r_addr_write,
                        r_data_dout, r_data_empty_n, r_data_read,
                        r_data_peek_dout, r_data_peek_empty_n, r_data_peek_read,
                    ])
                    wrapper_port_decls.extend([
                        f"output [63:0] {r_addr_din};",
                        f"input   {r_addr_full_n};",
                        f"output  {r_addr_write};",
                        f"input  {dw_str}{r_data_dout};",
                        f"input   {r_data_empty_n};",
                        f"output  {r_data_read};",
                        f"input  {dw_str}{r_data_peek_dout};",
                        f"input   {r_data_peek_empty_n};",
                        f"output  {r_data_peek_read};",
                        f"wire   [63:0] inner_{r_addr_din};",
                    ])

                    # Add 64-bit physical base address from s_axi_control to relative byte offset
                    wrapper_logic.append(f"assign {r_addr_din} = {r_offset_name} + inner_{r_addr_din};")
                    wrapper_logic.append(f"assign {r_data_peek_read} = 1'b0;")

                    inner_connections[in_r_addr_din] = f"inner_{r_addr_din}"
                    inner_connections[in_r_addr_full_n] = r_addr_full_n
                    inner_connections[in_r_addr_write] = r_addr_write
                    inner_connections[in_r_data_dout] = r_data_dout
                    inner_connections[in_r_data_empty_n] = r_data_empty_n
                    inner_connections[in_r_data_read] = r_data_read

                if is_writer:
                    in_w_addr_full_n = require_inner_port(task_name, inner_port_list, f"{pname}_write_addr", "_full_n")
                    in_w_addr_write = require_inner_port(task_name, inner_port_list, f"{pname}_write_addr", "_write")
                    in_w_data_din = require_inner_port(task_name, inner_port_list, f"{pname}_write_data", "_din")
                    in_w_data_full_n = require_inner_port(task_name, inner_port_list, f"{pname}_write_data", "_full_n")
                    in_w_data_write = require_inner_port(task_name, inner_port_list, f"{pname}_write_data", "_write")
                    in_w_resp_dout = find_inner_port(inner_port_list, f"{pname}_write_resp", "_dout")
                    in_w_resp_empty_n = find_inner_port(inner_port_list, f"{pname}_write_resp", "_empty_n")
                    in_w_resp_read = find_inner_port(inner_port_list, f"{pname}_write_resp", "_read")

                    data_w = inner_port_info.get(in_w_data_din, ("output", pw))[1]
                    dw_str = f"[{data_w-1}:0] " if data_w > 1 else ""

                    w_addr_din = f"{pname}_write_addr_din"
                    w_addr_full_n = f"{pname}_write_addr_full_n"
                    w_addr_write = f"{pname}_write_addr_write"
                    w_data_din = f"{pname}_write_data_din"
                    w_data_full_n = f"{pname}_write_data_full_n"
                    w_data_write = f"{pname}_write_data_write"
                    w_resp_dout = f"{pname}_write_resp_dout"
                    w_resp_empty_n = f"{pname}_write_resp_empty_n"
                    w_resp_read = f"{pname}_write_resp_read"
                    w_resp_peek_dout = f"{pname}_write_resp_peek_dout"
                    w_resp_peek_empty_n = f"{pname}_write_resp_peek_empty_n"
                    w_resp_peek_read = f"{pname}_write_resp_peek_read"

                    wrapper_ports.extend([
                        w_addr_din, w_addr_full_n, w_addr_write,
                        w_data_din, w_data_full_n, w_data_write,
                        w_resp_dout, w_resp_empty_n, w_resp_read,
                        w_resp_peek_dout, w_resp_peek_empty_n, w_resp_peek_read,
                    ])
                    wrapper_port_decls.extend([
                        f"output [63:0] {w_addr_din};",
                        f"input   {w_addr_full_n};",
                        f"output  {w_addr_write};",
                        f"output {dw_str}{w_data_din};",
                        f"input   {w_data_full_n};",
                        f"output  {w_data_write};",
                        f"input  [7:0] {w_resp_dout};",
                        f"input   {w_resp_empty_n};",
                        f"output  {w_resp_read};",
                        f"input  [7:0] {w_resp_peek_dout};",
                        f"input   {w_resp_peek_empty_n};",
                        f"output  {w_resp_peek_read};",
                        f"wire   [63:0] inner_{w_addr_din};",
                    ])

                    # Add 64-bit physical base address from s_axi_control to relative byte offset
                    wrapper_logic.append(f"assign {w_addr_din} = {w_offset_name} + inner_{w_addr_din};")
                    wrapper_logic.append(f"assign {w_resp_peek_read} = 1'b0;")

                    inner_connections[in_w_addr_din] = f"inner_{w_addr_din}"
                    inner_connections[in_w_addr_full_n] = w_addr_full_n
                    inner_connections[in_w_addr_write] = w_addr_write
                    inner_connections[in_w_data_din] = w_data_din
                    inner_connections[in_w_data_full_n] = w_data_full_n
                    inner_connections[in_w_data_write] = w_data_write

                    if in_w_resp_dout and in_w_resp_empty_n and in_w_resp_read:
                        inner_connections[in_w_resp_dout] = w_resp_dout
                        inner_connections[in_w_resp_empty_n] = w_resp_empty_n
                        inner_connections[in_w_resp_read] = w_resp_read
                    else:
                        wrapper_logic.append(f"assign {w_resp_read} = 1'b1;")

        # Connect inner instance ports safely (leave unused outputs open, tie unused inputs to 0)
        inner_inst_args = []
        for inp in inner_port_list:
            if inp in inner_connections:
                inner_inst_args.append(f"    .{inp}({inner_connections[inp]})")
            else:
                direction, width = inner_port_info.get(inp, ("input", 1))
                if direction == "output":
                    inner_inst_args.append(f"    .{inp}()")
                else:
                    inner_inst_args.append(f"    .{inp}({width}'d0)")

        ports_str = ",\n".join("    " + p for p in wrapper_ports)
        port_decls_str = "\n".join(wrapper_port_decls)
        logic_str = "\n".join(wrapper_logic)
        inner_args_str = ",\n".join(inner_inst_args)

        wrapper_code = f"""// ==============================================================
// TAPA Pass-Through Wrapper for {task_name}
// Generated by CHIP-KNN patch_task_rtl.py
// ==============================================================

`timescale 1 ns / 1 ps

module {task_name} (
{ports_str}
);

{port_decls_str}

{logic_str}

{task_name}_inner inner_inst (
{inner_args_str}
);

endmodule
"""
        with open(hdl_path, "w") as f:
            f.write(wrapper_code)
        with open(inner_hdl_path, "w") as f:
            f.write(new_inner_hdl)

        print(f"[patch_task_rtl] Wrapped {hdl_path} + {inner_hdl_path}")

        if os.path.isfile(tar_path):
            tmp_tar_dir = os.path.join(work_dir, f"tmp_tar_{task_name}")
            if os.path.exists(tmp_tar_dir):
                shutil.rmtree(tmp_tar_dir)
            os.makedirs(tmp_tar_dir, exist_ok=True)
            with tarfile.open(tar_path, "r") as tf:
                tf.extractall(path=tmp_tar_dir)
            shutil.copyfile(hdl_path, os.path.join(tmp_tar_dir, "hdl", f"{task_name}.v"))
            shutil.copyfile(inner_hdl_path, os.path.join(tmp_tar_dir, "hdl", f"{task_name}_inner.v"))
            with tarfile.open(tar_path, "w") as tf:
                for root, dirs, files in os.walk(tmp_tar_dir):
                    for file in files:
                        full_p = os.path.join(root, file)
                        rel_p = os.path.relpath(full_p, tmp_tar_dir)
                        tf.add(full_p, arcname=rel_p)
            shutil.rmtree(tmp_tar_dir)
            print(f"[patch_task_rtl] Updated {tar_path}")

    return True


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: patch_task_rtl.py <work_dir> <graph_json_path>")
        sys.exit(1)
    patch_tasks(sys.argv[1], sys.argv[2])
