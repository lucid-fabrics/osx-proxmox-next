#!/bin/bash
# Which CPUs of this host are the fast ones, when it has fast and slow cores (hybrid)?
#
#   hybrid_fast_cpus [SYSFS_ROOT]   prints a CPU list such as 0-15, or nothing on a host with one kind of core
#   bash hybridcpu.sh [SYSFS_ROOT]  the same, from the shell
#
# Emulated vCPUs wait on each other all the time (TLB shootdowns, barriers, locks), so one vCPU thread on a slow core
# holds the whole guest back. The rule is the same as src/osx_proxmox_next/hybrid_cpu.py (tests run both on one set of fixtures):
#   1. Intel hybrid: devices/cpu_core/cpus and devices/cpu_atom/cpus both exist, the fast set is cpu_core.
#   2. Else cpu_capacity (or cpufreq/cpuinfo_max_freq when some online CPU has no capacity) of every online CPU is sorted and cut at
#      its widest gap, if the faster side is at least 1.25 times the slower one. AMD's "preferred core" ranking on a homogeneous chip
#      spreads max frequency by about 10 %, so it never cuts; Zen 5 against Zen 5c is about 1.5, Arm big against LITTLE 1.5 to 2.
#   3. Else nothing: the host is homogeneous and nothing changes.
# Only online CPUs count; a missing file means "not hybrid", never an error. Fewer than 4 fast threads count as not hybrid.

_hy_read() { local v=""; [ -r "$1" ] && v=$(cat "$1" 2>/dev/null) || true; printf '%s' "$v"; }

# "0-3,8" -> "0 1 2 3 8" (nothing for a malformed list)
_hy_expand() {
  local part lo hi i out=""
  local IFS=,
  for part in $1; do
    part=${part//[[:space:]]/}
    [ -n "$part" ] || continue
    lo=${part%%-*}; hi=${part##*-}
    [[ $lo =~ ^[0-9]+$ && $hi =~ ^[0-9]+$ ]] || return 0
    [ "$hi" -ge "$lo" ] && [ "$hi" -le 65535 ] || return 0
    for ((i = 10#$lo; i <= 10#$hi; i++)); do out+="$i "; done
  done
  printf '%s' "$out" | tr ' ' '\n' | sort -n -u | tr '\n' ' '
}

# "0 1 2 3 8" -> "0-3,8"
_hy_format() {
  printf '%s\n' $1 | sort -n -u | awk 'NF { if (n && $1 == prev + 1) { prev = $1; next } if (n) out = out (out ? "," : "") (start == prev ? start : start "-" prev); start = prev = $1; n = 1 }
    END { if (n) out = out (out ? "," : "") (start == prev ? start : start "-" prev); print out }'
}

hybrid_fast_cpus() {
  local root=${1:-/sys} cpu_dir online c v leaf speeds found="" core atom fast="" slow=""
  cpu_dir=$root/devices/system/cpu
  online=$(_hy_expand "$(_hy_read "$cpu_dir/online")")
  if [ -z "${online// /}" ]; then
    for c in "$cpu_dir"/cpu[0-9]*; do [ -d "$c" ] && online+="${c##*/cpu} "; done
    online=$(printf '%s\n' $online | sort -n -u | tr '\n' ' ')
  fi
  [ -n "${online// /}" ] || return 0
  core=$(_hy_expand "$(_hy_read "$root/devices/cpu_core/cpus")")
  atom=$(_hy_expand "$(_hy_read "$root/devices/cpu_atom/cpus")")
  if [ -n "${core// /}" ] && [ -n "${atom// /}" ]; then
    for c in $core; do case " $online " in *" $c "*) fast+="$c " ;; esac; done
    for c in $atom; do case " $online " in *" $c "*) slow+="$c " ;; esac; done
    [ -n "$fast" ] && [ -n "$slow" ] && found=$fast
  else
    for leaf in cpu_capacity cpufreq/cpuinfo_max_freq; do
      speeds=""
      for c in $online; do
        v=$(_hy_read "$cpu_dir/cpu$c/$leaf")
        if [[ $v =~ ^[0-9]+$ ]] && [ "$((10#$v))" -gt 0 ]; then speeds+="$c $((10#$v))"$'\n'; else speeds=""; break; fi
      done
      [ -n "$speeds" ] || continue
      found=$(printf '%s' "$speeds" | awk '
        { cpu[NR] = $1; sp[NR] = $2; seen[$2] = 1 }
        END {
          n = 0; for (v in seen) vals[++n] = v + 0
          for (i = 1; i <= n; i++) for (j = i + 1; j <= n; j++) if (vals[j] < vals[i]) { t = vals[i]; vals[i] = vals[j]; vals[j] = t }
          best = 0; at = 0
          for (i = 1; i < n; i++) { r = vals[i + 1] / vals[i]; if (r > best) { best = r; at = i } }
          if (best < 1.25) exit
          cut = vals[at + 1]
          for (i = 1; i <= NR; i++) if (sp[i] + 0 >= cut) printf "%s ", cpu[i]
        }')
      break
    done
  fi
  local nfast nonline
  nfast=$(printf '%s\n' $found | grep -c .) || true
  nonline=$(printf '%s\n' $online | grep -c .) || true
  [ "$nfast" -ge 4 ] && [ "$nfast" -lt "$nonline" ] || return 0
  _hy_format "$found"
}

# The fast CPUs QEMU should be pinned to, or nothing. SNAPINTOSH_HYBRID=0 turns it off; SNAPINTOSH_FAST_CPUS=LIST replaces the detection
# (tests, odd hosts). The set is cut down to the CPUs this process may use (taskset, a cpuset, a container), so pinning never widens
# what the user allowed; under 4 left means no pin. Inside a VM the layout is invisible, so this is nothing and nothing changes.
hybrid_pin_cpus() {
  local fast allowed c v keep=""
  [ "${SNAPINTOSH_HYBRID:-1}" != 0 ] || return 0
  if [ -n "${SNAPINTOSH_FAST_CPUS+x}" ]; then fast=$SNAPINTOSH_FAST_CPUS; else fast=$(hybrid_fast_cpus "${SNAPINTOSH_SYSFS:-/sys}"); fi
  fast=$(_hy_format "$(_hy_expand "$fast")")
  [ -n "$fast" ] || return 0
  command -v taskset >/dev/null 2>&1 || return 0
  allowed=$(_hy_expand "$(awk '/^Cpus_allowed_list:/ { print $2 }' "${SNAPINTOSH_PROC_STATUS:-/proc/self/status}" 2>/dev/null)")
  if [ -n "${allowed// /}" ]; then
    for c in $(_hy_expand "$fast"); do case " $allowed " in *" $c "*) keep+="$c " ;; esac; done
    [ "$(printf '%s\n' $keep | grep -c .)" -ge 4 ] || return 0
    fast=$(_hy_format "$keep")
  fi
  printf '%s' "$fast"
}

# threads the guest and the renderer should be sized from: the pinned CPUs on a hybrid host, else nproc ($1 when nproc is missing)
hybrid_threads() {
  local fast; fast=$(hybrid_pin_cpus)
  if [ -n "$fast" ]; then _hy_expand "$fast" | wc -w | tr -d ' '; else nproc 2>/dev/null || echo "${1:-8}"; fi
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then hybrid_fast_cpus "${1:-/sys}"; fi
