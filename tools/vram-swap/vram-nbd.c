#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/nbd.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <unistd.h>

#define BLK_SIZE 4096ULL
#define STAGING_SIZE (1024ULL * 1024ULL)

typedef int CUresult;
typedef int CUdevice;
typedef void *CUcontext;
typedef uint64_t CUdeviceptr;

typedef CUresult (*fn_cuInit)(unsigned int);
typedef CUresult (*fn_cuDeviceGet)(CUdevice *, int);
typedef CUresult (*fn_cuCtxCreate_v2)(CUcontext *, unsigned int, CUdevice);
typedef CUresult (*fn_cuCtxDestroy_v2)(CUcontext);
typedef CUresult (*fn_cuMemAlloc_v2)(CUdeviceptr *, size_t);
typedef CUresult (*fn_cuMemFree_v2)(CUdeviceptr);
typedef CUresult (*fn_cuMemAllocHost_v2)(void **, size_t);
typedef CUresult (*fn_cuMemFreeHost)(void *);
typedef CUresult (*fn_cuMemcpyHtoD_v2)(CUdeviceptr, const void *, size_t);
typedef CUresult (*fn_cuMemcpyDtoH_v2)(void *, CUdeviceptr, size_t);
typedef CUresult (*fn_cuCtxSynchronize)(void);

struct cuda_api {
    void *lib;
    fn_cuInit init;
    fn_cuDeviceGet device_get;
    fn_cuCtxCreate_v2 ctx_create;
    fn_cuCtxDestroy_v2 ctx_destroy;
    fn_cuMemAlloc_v2 mem_alloc;
    fn_cuMemFree_v2 mem_free;
    fn_cuMemAllocHost_v2 host_alloc;
    fn_cuMemFreeHost host_free;
    fn_cuMemcpyHtoD_v2 htod;
    fn_cuMemcpyDtoH_v2 dtoh;
    fn_cuCtxSynchronize ctx_sync;
};

static uint64_t ntohll_u64(uint64_t v) {
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    return ((uint64_t)ntohl((uint32_t)(v & 0xffffffffULL)) << 32) |
           (uint64_t)ntohl((uint32_t)(v >> 32));
#else
    return v;
#endif
}

static int read_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    while (len > 0) {
        ssize_t n = read(fd, p, len);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        if (n == 0)
            return -1;
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

static int write_exact(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 0) {
        ssize_t n = write(fd, p, len);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        p += n;
        len -= (size_t)n;
    }
    return 0;
}

#define LOAD_SYM(api, field, name)                                      \
    do {                                                                \
        void *sym = dlsym((api)->lib, (name));                          \
        if (!sym) {                                                     \
            fprintf(stderr, "dlsym(%s) failed: %s\n", (name), dlerror()); \
            return -1;                                                  \
        }                                                               \
        memcpy(&(api)->field, &sym, sizeof(sym));                       \
    } while (0)

static int load_cuda(struct cuda_api *cu) {
    memset(cu, 0, sizeof(*cu));
    cu->lib = dlopen("libcuda.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!cu->lib) {
        fprintf(stderr, "dlopen(libcuda.so.1) failed: %s\n", dlerror());
        return -1;
    }
    LOAD_SYM(cu, init, "cuInit");
    LOAD_SYM(cu, device_get, "cuDeviceGet");
    LOAD_SYM(cu, ctx_create, "cuCtxCreate_v2");
    LOAD_SYM(cu, ctx_destroy, "cuCtxDestroy_v2");
    LOAD_SYM(cu, mem_alloc, "cuMemAlloc_v2");
    LOAD_SYM(cu, mem_free, "cuMemFree_v2");
    LOAD_SYM(cu, host_alloc, "cuMemAllocHost_v2");
    LOAD_SYM(cu, host_free, "cuMemFreeHost");
    LOAD_SYM(cu, htod, "cuMemcpyHtoD_v2");
    LOAD_SYM(cu, dtoh, "cuMemcpyDtoH_v2");
    LOAD_SYM(cu, ctx_sync, "cuCtxSynchronize");
    return 0;
}

static int cuda_setup(struct cuda_api *cu, CUcontext *ctx, CUdeviceptr *dptr,
                      uint8_t **staging, size_t vram_bytes) {
    CUdevice dev = 0;
    CUresult rc;

    if ((rc = cu->init(0)) != 0) {
        fprintf(stderr, "cuInit failed: %d\n", rc);
        return -1;
    }
    if ((rc = cu->device_get(&dev, 0)) != 0) {
        fprintf(stderr, "cuDeviceGet(0) failed: %d\n", rc);
        return -1;
    }
    if ((rc = cu->ctx_create(ctx, 0, dev)) != 0) {
        fprintf(stderr, "cuCtxCreate_v2 failed: %d\n", rc);
        return -1;
    }
    if ((rc = cu->mem_alloc(dptr, vram_bytes)) != 0) {
        fprintf(stderr, "cuMemAlloc_v2(%zu MB) failed: %d\n", vram_bytes >> 20, rc);
        cu->ctx_destroy(*ctx);
        return -1;
    }
    if ((rc = cu->host_alloc((void **)staging, STAGING_SIZE)) != 0) {
        fprintf(stderr, "cuMemAllocHost_v2 failed: %d\n", rc);
        cu->mem_free(*dptr);
        cu->ctx_destroy(*ctx);
        return -1;
    }
    return 0;
}

static void cuda_teardown(struct cuda_api *cu, CUcontext ctx, CUdeviceptr dptr, uint8_t *staging) {
    if (staging)
        cu->host_free(staging);
    if (dptr)
        cu->mem_free(dptr);
    if (ctx)
        cu->ctx_destroy(ctx);
    if (cu->lib)
        dlclose(cu->lib);
}

static int run_self_test(size_t mb) {
    struct cuda_api cu;
    CUcontext ctx = NULL;
    CUdeviceptr dptr = 0;
    uint8_t *staging = NULL;
    size_t total = mb * 1024ULL * 1024ULL;

    if (mb == 0 || mb > 8192) {
        fprintf(stderr, "Invalid self-test size: %zu MB\n", mb);
        return 1;
    }
    if (load_cuda(&cu) != 0)
        return 1;
    if (cuda_setup(&cu, &ctx, &dptr, &staging, total) != 0) {
        dlclose(cu.lib);
        return 1;
    }

    for (size_t off = 0; off < total; off += STAGING_SIZE) {
        size_t chunk = total - off;
        if (chunk > STAGING_SIZE)
            chunk = STAGING_SIZE;
        for (size_t i = 0; i < chunk; i++)
            staging[i] = (uint8_t)(((off + i) * 131ULL + 17ULL) & 0xffU);
        if (cu.htod(dptr + off, staging, chunk) != 0) {
            fprintf(stderr, "cuMemcpyHtoD failed at %zu\n", off);
            cuda_teardown(&cu, ctx, dptr, staging);
            return 1;
        }
    }

    for (size_t off = 0; off < total; off += STAGING_SIZE) {
        size_t chunk = total - off;
        if (chunk > STAGING_SIZE)
            chunk = STAGING_SIZE;
        memset(staging, 0, chunk);
        if (cu.dtoh(staging, dptr + off, chunk) != 0) {
            fprintf(stderr, "cuMemcpyDtoH failed at %zu\n", off);
            cuda_teardown(&cu, ctx, dptr, staging);
            return 1;
        }
        for (size_t i = 0; i < chunk; i++) {
            uint8_t exp = (uint8_t)(((off + i) * 131ULL + 17ULL) & 0xffU);
            if (staging[i] != exp) {
                fprintf(stderr, "Verify mismatch at %zu: got 0x%02x expected 0x%02x\n",
                        off + i, staging[i], exp);
                cuda_teardown(&cu, ctx, dptr, staging);
                return 1;
            }
        }
    }

    cuda_teardown(&cu, ctx, dptr, staging);
    printf("vram-nbd self-test OK (%zu MiB verified)\n", mb);
    return 0;
}

struct nbd_thread_arg {
    int nbd_fd;
    int err;
};

static void *nbd_do_it_thread(void *p) {
    struct nbd_thread_arg *arg = (struct nbd_thread_arg *)p;
    if (ioctl(arg->nbd_fd, NBD_DO_IT) < 0)
        arg->err = errno;
    return NULL;
}

static int g_nbd_fd = -1;
static void on_sig(int sig) {
    (void)sig;
    if (g_nbd_fd >= 0)
        ioctl(g_nbd_fd, NBD_DISCONNECT);
}

int main(int argc, char **argv) {
    if (argc == 3 && strcmp(argv[1], "--self-test") == 0) {
        return run_self_test((size_t)strtoull(argv[2], NULL, 10));
    }
    if (argc != 3) {
        fprintf(stderr, "Usage: %s <nbd_dev> <size_mb> | %s --self-test <size_mb>\n",
                argv[0], argv[0]);
        return 2;
    }

    const char *nbd_dev = argv[1];
    uint64_t size_mb = strtoull(argv[2], NULL, 10);
    if (size_mb < 64 || size_mb > 10240) {
        fprintf(stderr, "size_mb out of range (64..10240): %" PRIu64 "\n", size_mb);
        return 2;
    }
    uint64_t total_bytes = size_mb * 1024ULL * 1024ULL;

    if (mlockall(MCL_CURRENT | MCL_FUTURE) != 0)
        perror("warning: mlockall");

    struct cuda_api cu;
    CUcontext ctx = NULL;
    CUdeviceptr dptr = 0;
    uint8_t *staging = NULL;
    if (load_cuda(&cu) != 0)
        return 1;
    if (cuda_setup(&cu, &ctx, &dptr, &staging, (size_t)total_bytes) != 0) {
        dlclose(cu.lib);
        return 1;
    }

    int sp[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sp) != 0) {
        perror("socketpair");
        cuda_teardown(&cu, ctx, dptr, staging);
        return 1;
    }

    int nbd_fd = open(nbd_dev, O_RDWR);
    if (nbd_fd < 0) {
        perror("open nbd");
        close(sp[0]);
        close(sp[1]);
        cuda_teardown(&cu, ctx, dptr, staging);
        return 1;
    }
    g_nbd_fd = nbd_fd;
    signal(SIGTERM, on_sig);
    signal(SIGINT, on_sig);

    if (ioctl(nbd_fd, NBD_CLEAR_SOCK) < 0 ||
        ioctl(nbd_fd, NBD_SET_BLKSIZE, (unsigned long)BLK_SIZE) < 0 ||
        ioctl(nbd_fd, NBD_SET_SIZE_BLOCKS, (unsigned long)(total_bytes / BLK_SIZE)) < 0 ||
        ioctl(nbd_fd, NBD_SET_SOCK, sp[1]) < 0) {
        perror("nbd ioctl setup");
        close(nbd_fd);
        close(sp[0]);
        close(sp[1]);
        cuda_teardown(&cu, ctx, dptr, staging);
        return 1;
    }

    struct nbd_thread_arg targ = {.nbd_fd = nbd_fd, .err = 0};
    pthread_t tid;
    if (pthread_create(&tid, NULL, nbd_do_it_thread, &targ) != 0) {
        perror("pthread_create");
        ioctl(nbd_fd, NBD_CLEAR_SOCK);
        close(nbd_fd);
        close(sp[0]);
        close(sp[1]);
        cuda_teardown(&cu, ctx, dptr, staging);
        return 1;
    }

    for (;;) {
        struct nbd_request req;
        struct nbd_reply rep;
        if (read_exact(sp[0], &req, sizeof(req)) != 0)
            break;
        if (ntohl(req.magic) != NBD_REQUEST_MAGIC) {
            fprintf(stderr, "Bad NBD magic: 0x%x\n", ntohl(req.magic));
            break;
        }

        uint32_t type = ntohl(req.type) & 0xffffU;
        uint64_t from = ntohll_u64(req.from);
        uint32_t len = ntohl(req.len);

        rep.magic = htonl(NBD_REPLY_MAGIC);
        rep.error = htonl(0);
        memcpy(rep.handle, req.handle, sizeof(rep.handle));

        if (type == NBD_CMD_DISC) {
            break;
        } else if (type == NBD_CMD_FLUSH) {
            if (cu.ctx_sync() != 0)
                rep.error = htonl(EIO);
            if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                break;
        } else if (type == NBD_CMD_READ) {
            if (from + len > total_bytes) {
                rep.error = htonl(EINVAL);
                if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                    break;
                continue;
            }
            if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                break;
            uint32_t done = 0;
            while (done < len) {
                uint32_t chunk = len - done;
                if (chunk > STAGING_SIZE)
                    chunk = (uint32_t)STAGING_SIZE;
                if (cu.dtoh(staging, dptr + from + done, chunk) != 0) {
                    fprintf(stderr, "cuMemcpyDtoH error\n");
                    goto out;
                }
                if (write_exact(sp[0], staging, chunk) != 0)
                    goto out;
                done += chunk;
            }
        } else if (type == NBD_CMD_WRITE) {
            if (from + len > total_bytes) {
                rep.error = htonl(EINVAL);
                uint32_t rem = len;
                while (rem > 0) {
                    uint32_t chunk = rem > STAGING_SIZE ? (uint32_t)STAGING_SIZE : rem;
                    if (read_exact(sp[0], staging, chunk) != 0)
                        goto out;
                    rem -= chunk;
                }
                if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                    break;
                continue;
            }
            uint32_t done = 0;
            int io_err = 0;
            while (done < len) {
                uint32_t chunk = len - done;
                if (chunk > STAGING_SIZE)
                    chunk = (uint32_t)STAGING_SIZE;
                if (read_exact(sp[0], staging, chunk) != 0)
                    goto out;
                if (!io_err && cu.htod(dptr + from + done, staging, chunk) != 0)
                    io_err = 1;
                done += chunk;
            }
            if (io_err)
                rep.error = htonl(EIO);
            if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                break;
        } else {
            if (write_exact(sp[0], &rep, sizeof(rep)) != 0)
                break;
        }
    }

out:
    ioctl(nbd_fd, NBD_DISCONNECT);
    close(sp[0]);
    pthread_join(tid, NULL);
    ioctl(nbd_fd, NBD_CLEAR_SOCK);
    close(nbd_fd);
    close(sp[1]);
    cuda_teardown(&cu, ctx, dptr, staging);
    return 0;
}
