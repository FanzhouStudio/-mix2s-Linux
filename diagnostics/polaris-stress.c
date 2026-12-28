#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <linux/fs.h>

static atomic_int g_stop = 0;
static atomic_uint_fast64_t g_pf_ops = 0;
static atomic_uint_fast64_t g_cow_ops = 0;
static atomic_uint_fast64_t g_cpu_ops = 0;
static atomic_uint_fast64_t g_ufs_ops = 0;
static atomic_uint_fast64_t g_ufs_bytes = 0;
static atomic_uint_fast64_t g_ufs_errs = 0;

static pthread_mutex_t g_mtx = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_shared_counter = 0;

struct cfg {
    int mode_pf;
    int mode_cpu;
    int mode_ufs;
    int threads;
    int mb;
    int secs;
    const char *dev;
};

static double mono_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static uint64_t xorshift64(uint64_t *s) {
    uint64_t x = *s;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    *s = x;
    return x;
}

struct worker_arg {
    int id;
    const struct cfg *c;
};

static void *pf_worker(void *arg) {
    const struct worker_arg *wa = arg;
    size_t sz = (size_t)wa->c->mb * 1024ULL * 1024ULL;
    size_t pg = (size_t)sysconf(_SC_PAGESIZE);
    if (sz < pg * 16) sz = pg * 16;
    uint64_t iter = 0;

    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        uint8_t *p = mmap(NULL, sz, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            usleep(10000);
            continue;
        }
        /* Touch every page to stress clear_page / handle_mm_fault */
        for (size_t off = 0; off < sz; off += pg) {
            p[off] = (uint8_t)(off ^ iter ^ wa->id);
        }
        atomic_fetch_add_explicit(&g_pf_ops, sz / pg, memory_order_relaxed);

        /* Periodically fork + COW write to stress do_wp_page */
        if ((iter & 3) == 0) {
            pid_t pid = fork();
            if (pid == 0) {
                size_t cow_lim = sz < (4ULL * 1024 * 1024) ? sz : (4ULL * 1024 * 1024);
                for (size_t off = 0; off < cow_lim; off += pg) {
                    p[off] = (uint8_t)(p[off] + 1);
                }
                _exit(0);
            } else if (pid > 0) {
                int st = 0;
                waitpid(pid, &st, 0);
                atomic_fetch_add_explicit(&g_cow_ops, 1, memory_order_relaxed);
            }
        }
        munmap(p, sz);
        iter++;
    }
    return NULL;
}

static void *cpu_worker(void *arg) {
    const struct worker_arg *wa = arg;
    uint64_t st = 0x9e3779b97f4a7c15ULL ^ (uint64_t)(wa->id + 1) * 0xbf58476d1ce4e5b9ULL;
    uint64_t local = 0;
    struct timespec slp = { .tv_sec = 0, .tv_nsec = 200000 }; /* 200 us */

    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        uint64_t acc = st;
        for (int i = 0; i < 8192; i++) {
            acc = xorshift64(&st) ^ (acc * 6364136223846793005ULL + 1442695040888963407ULL);
        }
        /* Mutex contention + atomic churn */
        pthread_mutex_lock(&g_mtx);
        g_shared_counter ^= acc;
        pthread_mutex_unlock(&g_mtx);
        local += 8192;
        if ((local & 0x1ffff) == 0) {
            sched_yield();
            clock_nanosleep(CLOCK_MONOTONIC, 0, &slp, NULL);
        }
        atomic_fetch_add_explicit(&g_cpu_ops, 8192, memory_order_relaxed);
    }
    return NULL;
}

static void *ufs_worker(void *arg) {
    const struct worker_arg *wa = arg;
    int fd = open(wa->c->dev, O_RDONLY);
    if (fd < 0) {
        fprintf(stderr, "ufs-ro[%d]: open(%s) failed: %s\n",
                wa->id, wa->c->dev, strerror(errno));
        atomic_fetch_add_explicit(&g_ufs_errs, 1, memory_order_relaxed);
        return NULL;
    }
    uint64_t dev_sz = 0;
    if (ioctl(fd, BLKGETSIZE64, &dev_sz) != 0 || dev_sz < 4096) {
        off_t end = lseek(fd, 0, SEEK_END);
        if (end > 0) dev_sz = (uint64_t)end;
    }
    if (dev_sz < 65536) {
        fprintf(stderr, "ufs-ro[%d]: invalid size for %s\n", wa->id, wa->c->dev);
        close(fd);
        atomic_fetch_add_explicit(&g_ufs_errs, 1, memory_order_relaxed);
        return NULL;
    }
    const size_t bsz = 65536;
    void *buf = NULL;
    if (posix_memalign(&buf, 4096, bsz) != 0 || !buf) {
        close(fd);
        atomic_fetch_add_explicit(&g_ufs_errs, 1, memory_order_relaxed);
        return NULL;
    }
    uint64_t st = 0xd1b54a32d192ed03ULL ^ (uint64_t)(wa->id + 17);
    uint64_t max_blk = (dev_sz - bsz) / 4096;
    uint64_t seq = 0;
    uint64_t i = 0;

    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        uint64_t off;
        if ((i & 1) == 0) {
            off = (xorshift64(&st) % (max_blk ? max_blk : 1)) * 4096;
        } else {
            off = (seq % (max_blk ? max_blk : 1)) * 4096;
            seq += bsz / 4096;
        }
        ssize_t n = pread(fd, buf, bsz, (off_t)off);
        if (n < 0) {
            atomic_fetch_add_explicit(&g_ufs_errs, 1, memory_order_relaxed);
            usleep(10000);
        } else {
            atomic_fetch_add_explicit(&g_ufs_ops, 1, memory_order_relaxed);
            atomic_fetch_add_explicit(&g_ufs_bytes, (uint64_t)n, memory_order_relaxed);
        }
        i++;
    }
    free(buf);
    close(fd);
    return NULL;
}

static void usage(const char *p) {
    fprintf(stderr,
        "Usage: %s --mode <pagefault|cpu|ufs-ro|all> [--threads N] [--mb M] [--secs S] [--dev /dev/sda]\n",
        p);
}

int main(int argc, char **argv) {
    struct cfg c = { .threads = 4, .mb = 32, .secs = 60, .dev = "/dev/sda" };
    const char *mode = NULL;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--mode") && i + 1 < argc) mode = argv[++i];
        else if (!strcmp(argv[i], "--threads") && i + 1 < argc) c.threads = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--mb") && i + 1 < argc) c.mb = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--secs") && i + 1 < argc) c.secs = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--dev") && i + 1 < argc) c.dev = argv[++i];
        else { usage(argv[0]); return 2; }
    }
    if (!mode) { usage(argv[0]); return 2; }
    if (!strcmp(mode, "pagefault")) c.mode_pf = 1;
    else if (!strcmp(mode, "cpu")) c.mode_cpu = 1;
    else if (!strcmp(mode, "ufs-ro")) c.mode_ufs = 1;
    else if (!strcmp(mode, "all")) { c.mode_pf = 1; c.mode_cpu = 1; }
    else { usage(argv[0]); return 2; }

    if (c.threads < 1) c.threads = 1;
    if (c.threads > 64) c.threads = 64;
    if (c.mb < 1) c.mb = 1;
    if (c.secs < 1) c.secs = 1;

    int total = (c.mode_pf + c.mode_cpu + c.mode_ufs) * c.threads;
    pthread_t *th = calloc((size_t)total, sizeof(*th));
    struct worker_arg *wa = calloc((size_t)total, sizeof(*wa));
    if (!th || !wa) { perror("calloc"); return 1; }

    printf("START mode=%s threads=%d mb=%d secs=%d dev=%s mono=%.3f\n",
           mode, c.threads, c.mb, c.secs, c.dev, mono_sec());
    fflush(stdout);

    int k = 0;
    if (c.mode_pf) {
        for (int i = 0; i < c.threads; i++, k++) {
            wa[k] = (struct worker_arg){ .id = i, .c = &c };
            pthread_create(&th[k], NULL, pf_worker, &wa[k]);
        }
    }
    if (c.mode_cpu) {
        for (int i = 0; i < c.threads; i++, k++) {
            wa[k] = (struct worker_arg){ .id = i, .c = &c };
            pthread_create(&th[k], NULL, cpu_worker, &wa[k]);
        }
    }
    if (c.mode_ufs) {
        for (int i = 0; i < c.threads; i++, k++) {
            wa[k] = (struct worker_arg){ .id = i, .c = &c };
            pthread_create(&th[k], NULL, ufs_worker, &wa[k]);
        }
    }

    double t0 = mono_sec();
    for (int s = 1; s <= c.secs; s++) {
        sleep(1);
        printf("T+%03ds mono=%.3f pf_pages=%" PRIu64 " cow=%" PRIu64
               " cpu_ops=%" PRIu64 " ufs_ops=%" PRIu64 " ufs_MiB=%.1f ufs_err=%" PRIu64 "\n",
               s, mono_sec() - t0,
               (uint64_t)atomic_load_explicit(&g_pf_ops, memory_order_relaxed),
               (uint64_t)atomic_load_explicit(&g_cow_ops, memory_order_relaxed),
               (uint64_t)atomic_load_explicit(&g_cpu_ops, memory_order_relaxed),
               (uint64_t)atomic_load_explicit(&g_ufs_ops, memory_order_relaxed),
               (double)atomic_load_explicit(&g_ufs_bytes, memory_order_relaxed) / 1048576.0,
               (uint64_t)atomic_load_explicit(&g_ufs_errs, memory_order_relaxed));
        fflush(stdout);
    }
    atomic_store_explicit(&g_stop, 1, memory_order_relaxed);
    for (int i = 0; i < k; i++) pthread_join(th[i], NULL);
    printf("DONE mode=%s elapsed=%.3f shared=0x%016" PRIx64 "\n",
           mode, mono_sec() - t0, g_shared_counter);
    free(th);
    free(wa);
    return 0;
}