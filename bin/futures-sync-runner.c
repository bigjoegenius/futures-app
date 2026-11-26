/*
 * futures-sync-runner — launchd entry point for com.joe.futures-sync.
 *
 * Why this exists (2026-09-26): macOS privacy (TCC) charges every file access
 * made by a launchd job to the job's *responsible* process. When the plist
 * pointed straight at sync_from_adamserver.sh, that was /bin/bash — an Apple
 * platform binary, which TCC refuses to prompt for — so every read of
 * ~/Desktop (iCloud "Created by claude") failed with EPERM and the reports
 * push (push_rev=23, dossier push silently skipped) never ran.
 *
 * This binary becomes the responsible process instead. It is NOT a platform
 * binary, so macOS can prompt for — and store — a grant scoped to the Desktop
 * folder only (System Settings > Privacy & Security > Files & Folders), with
 * no Full Disk Access anywhere.
 *
 * Least privilege: it ignores its arguments and can only run the one script
 * below. It must posix_spawn + wait, never exec: exec would swap this image
 * for /bin/bash and TCC would see bash again.
 *
 * TCC pins the grant to this binary's code hash — recompiling means clicking
 * Allow again. Build (see build_runner.sh):
 *   clang -O2 -o futures-sync-runner futures-sync-runner.c
 *   codesign -s - -f -i com.joe.futures-sync-runner futures-sync-runner
 */
#include <errno.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <sys/wait.h>

#define SCRIPT "/Users/joethieme/trading/futures-app/sync_from_adamserver.sh"

extern char **environ;
static volatile pid_t child = 0;

/* launchd stops a job with SIGTERM — pass it on so the script's own
 * EXIT trap (lock cleanup) still runs. */
static void forward(int sig) {
    if (child > 0) kill(child, sig);
}

int main(void) {
    char *argv[] = {"/bin/bash", SCRIPT, NULL};
    signal(SIGTERM, forward);
    signal(SIGINT, forward);
    signal(SIGHUP, forward);

    pid_t pid;
    int err = posix_spawn(&pid, "/bin/bash", NULL, NULL, argv, environ);
    if (err != 0) {
        fprintf(stderr, "futures-sync-runner: posix_spawn failed (%d)\n", err);
        return 1;
    }
    child = pid;

    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return 1;  /* EINTR = a forwarded signal; retry */
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    return 128 + WTERMSIG(status);
}
