// Hide the Arm Scalable Matrix Extension (SME, SME2) from a macOS process.
//
// Apple M4 cores have SME2. Linux VMs on the same Mac (Docker Desktop, Lima)
// do not get it: the hypervisor does not pass it through, so the guest's
// /proc/cpuinfo has no "sme". Libraries such as XNNPACK pick their matrix
// kernels by asking the OS what the CPU supports, which on macOS means
// sysctlbyname("hw.optional.arm.FEAT_SME2") and friends. This library
// answers 0 for every SME query, so a native run uses the same NEON kernels
// the container must use, on the same cores, without a VM in between. It
// is an experiment tool for docs/observability/container-gap.md:
//
//     clang -dynamiclib -o tmp/hide_sme.dylib scripts/hide_sme/hide_sme.c
//     DYLD_INSERT_LIBRARIES=tmp/hide_sme.dylib worker/.venv/bin/python scripts/pose_bench.py ...
//
// HIDE_SME_LOG=1 prints each query it answered. DYLD_INSERT_LIBRARIES only
// works for binaries without the hardened runtime (the uv-installed Python
// the worker venv uses has none).
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>

static int hide_sme_sysctlbyname(const char *name, void *oldp, size_t *oldlenp, void *newp, size_t newlen) {
    if (name && strstr(name, "hw.optional.arm.") && strstr(name, "SME")) {
        if (getenv("HIDE_SME_LOG")) fprintf(stderr, "hide_sme: %s -> 0\n", name);
        if (oldp && oldlenp && *oldlenp >= sizeof(int)) {
            memset(oldp, 0, *oldlenp);
        }
        return 0;
    }
    return sysctlbyname(name, oldp, oldlenp, newp, newlen);
}

// dyld's interpose table: calls to sysctlbyname from every other image go
// to the function above; its own call goes to the real one.
__attribute__((used)) static struct {
    const void *replacement;
    const void *original;
} interposers[] __attribute__((section("__DATA,__interpose"))) = {
    {(const void *)hide_sme_sysctlbyname, (const void *)sysctlbyname},
};
