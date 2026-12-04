# The AppArmor profile that containerd 2.3.8 (contrib/apparmor/template.go)
# generates for containers on an Ubuntu host where containerd itself runs
# unconfined, rendered for the k3s VM that scripts/hosted.sh runs.
#
# Why it is here: the containerd that k3s embeds (2.3.7 as of v1.36.7) loads
# the previous version of this profile, which lets the processes of a
# container signal each other only under the label
# "cri-containerd.apparmor.d". Ubuntu 26.04 sets
# kernel.apparmor_restrict_unprivileged_unconfined=1, under which runc's
# change into that profile is converted to the stacked label
# "cri-containerd.apparmor.d//&unconfined", so every signal between two
# processes of a container, or from a process to itself, is denied. Go
# programs need such a signal for setuid and for preemption: Postgres's gosu
# hangs before it starts the server, and the api is restarted by its probes.
# containerd/containerd#14485 is the report, #14487 the fix (the two
# "//&unconfined" rules below), k3s-io/k3s#15079 tracks k3s picking it up.
#
# scripts/hosted.sh installs this file as /etc/apparmor.d/cri-containerd.apparmor.d
# in the VM, where apparmor.service loads it at boot before k3s starts, and
# containerd keeps a profile that is already loaded. Remove the file and the
# install step once k3s ships containerd 2.3.8 or later.
abi <abi/3.0>,

#include <tunables/global>

profile cri-containerd.apparmor.d flags=(attach_disconnected,mediate_deleted) {
  #include <abstractions/base>

  network,
  # Disallow AF_ALG (Linux kernel crypto API); see https://copy.fail/
  deny network alg,
  # Disallow AF_VSOCK to prevent host/guest communication.
  deny network vsock,
  capability,
  file,
  umount,
  # Host (privileged) processes may send signals to container processes.
  signal (receive) peer=unconfined,
  # runc may send signals to container processes.
  signal (receive) peer=runc,
  # crun may send signals to container processes.
  signal (receive) peer=crun,
  # Manager may send signals to container processes.
  signal (receive) peer=unconfined,
  # Container processes may send signals amongst themselves.
  signal (send,receive) peer=cri-containerd.apparmor.d,
  # With kernel.apparmor_restrict_unprivileged_unconfined=1, an unprivileged
  # profile change is converted to stacking, producing "cri-containerd.apparmor.d//&unconfined".
  # Allow signals to peers with this stacked label as well.
  signal (send,receive) peer=cri-containerd.apparmor.d//&unconfined,

  deny @{PROC}/* w,   # deny write for all files directly in /proc (not in a subdir)
  # deny write to files not in /proc/<number>/** or /proc/sys/**
  deny @{PROC}/{[^1-9/],[^1-9/][^0-9/],[^1-9s/][^0-9y/][^0-9s/],[^1-9/][^0-9/][^0-9/][^0-9/]*}/** w,
  deny @{PROC}/sys/[^k]** w,  # deny /proc/sys except /proc/sys/k* (effectively /proc/sys/kernel)
  deny @{PROC}/sys/kernel/{?,??,[^s][^h][^m]**} w,  # deny everything except shm* in /proc/sys/kernel/
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/kcore rwklx,

  deny mount,

  deny /sys/[^f]*/** wklx,
  deny /sys/f[^s]*/** wklx,
  deny /sys/fs/[^c]*/** wklx,
  deny /sys/fs/c[^g]*/** wklx,
  deny /sys/fs/cg[^r]*/** wklx,
  deny /sys/firmware/** rwklx,
  deny /sys/devices/virtual/powercap/** rwklx,
  deny /sys/kernel/security/** rwklx,

  # allow processes within the container to trace each other,
  # provided all other LSM and yama setting allow it.
  ptrace (trace,tracedby,read,readby) peer=cri-containerd.apparmor.d,
  # Same stacked-label peer as the signal rule above.
  ptrace (trace,tracedby,read,readby) peer=cri-containerd.apparmor.d//&unconfined,
}
