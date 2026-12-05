# Where the QEMU CPU time goes in a boot

Measured on 2026-12-05 on the lab runner (VM 310, 24 vCPUs, 16 GiB, Debian 13, kernel 6.12) with the clean series build
(`qemu-system-aarch64` md5 `b76aaa86593b9ac0997e193b11c5bfdf`, main at `6ad74bf1`, no PGO), guest 8 GiB and 12 vCPUs, warm
translation pack, every switch at its default. Unsampled boots to the desktop took 91.4 to 100.8 s and 813 to 951 s of QEMU CPU
(median 97.8 s and 881 s, n=5). Two more boots of the same binary hung before the desktop (386 s and 452 s, "no guest ssh"), so
leave a boot out of a median only when it shows that signature.

## How it was sampled

`perf record -g -e cpu-clock -F 199 -p <qemu pid>` from QEMU start to the desktop, then
`perf report --stdio --no-children -g none --sort dso,symbol`. The runner has no hardware PMU (the Proxmox host runs KVM with
`enable_pmu=N`), so cycles, instructions and dTLB or iTLB events are not available there and the sampling is by clock. The
sampled boot took 127.6 s. perf shows all generated code as one object (`[JIT] tid N`), so the table cannot split it by guest
function. The buckets are a regex classification of the symbol names.

## Buckets, percent of QEMU CPU samples

```
55.9  generated code (JIT)
11.7  softmmu and memory helpers: get_phys_addr_nogpc 1.9, tlb_set_page_full 1.4, do_ld_8 1.0, probe_access_internal 0.9, victim_tlb_hit 0.7
 6.9  TB lookup: qht_lookup_custom 2.2, helper_ibc_miss 1.4, tb_lookup_cmp 0.8, cpu_exec_loop 0.7, helper_lookup_tb_ptr 0.5
 6.2  translation: tcg_gen_code 1.6, liveness_pass_1 1.3, tcg_optimize 0.3
 5.1  TLB flush, jump cache flush, broadcast: tcg_flush_jmp_cache 1.7, tlb_reset_dirty 1.4, tlb_bc_sync 1.0
 3.8  other target helpers: is_guarded_page 0.5, helper_guarded_page_check 0.4, helper_access_check_cp_reg 0.2
 2.4  libc, glib, libgcc (g_hash_table_lookup 0.5)
 2.2  kernel (clear_page_erms 0.4)
 1.7  host atomic read-modify-write helpers: atomic_mmu_lookup 0.6, helper_atomic_cmpxchgq_le 0.3, helper_atomic_fetch_addl_le 0.3
 1.2  BQL and locking: bql_lock_impl 0.9
 1.1  other QEMU core
 0.2  renderer libraries
 0.0  stop-the-world atomics (cpu_exec_end 0.01)
 1.6  tail of symbols under 0.01 each
```

By thread: the 12 vCPU threads are 97.2 %, the main loop and I/O thread 1.6 %, the renderer threads about 0.5 %.

## Ideas that measured no gain

Guest RAM on 2 MiB pages. The guest RAM memfd runs on 4 KiB host pages because
`/sys/kernel/mm/transparent_hugepage/shmem_enabled` is `never` on Debian 13. QEMU already calls `madvise(MADV_HUGEPAGE)` on
every RAM block (`system/physmem.c`), so `echo advise` into that file is all it takes, and then 6.5 to 8 GiB of the memfd is
mapped by PMDs. On the runner it made the boot slower, not faster: over five boots 112.5 s and 1057 s of QEMU CPU at the median (106.8 to
161.1 s; 130.7, 161.1 and 106.8 s with `defrag=madvise`, where direct compaction stalled the vCPUs and `compact_stall` reached 9266,
and 112.5 and 106.8 s with `defrag=defer`), against 97.8 s and 881 s (91.4 to 100.8 s) with it off. A sixth boot, right after
dropping the page cache, took 323.9 s and is left out. The runner is itself a VM whose RAM is 4 KiB backed on the
Proxmox host (352 MB of 6.8 GB huge), so the hardware TLB entry stays 4 KiB whatever the guest kernel does, and the dTLB
miss counts that would show a benefit on a bare-metal host cannot be read there. Not shipped. Retest on bare metal with a PMU
before adding a `check-host` line for it.

Stop-the-world atomics. A uprobe count over a whole boot saw `cpu_exec_step_atomic` 0 times, `cpu_loop_exit_atomic` 0 times and
`start_exclusive` twice, and the profile has no sample in them. The QEMU build has `CONFIG_CMPXCHG128`, so the 128-bit
exclusive and compare-and-swap paths already run as host atomics (the 1.7 % row above). Not shipped, there is nothing to take
out. To count it again without a rebuild:

```
perf probe -x $QEMU cpu_exec_step_atomic
perf stat -e probe_qemu:cpu_exec_step_atomic -p <qemu pid> -- sleep 100
```
