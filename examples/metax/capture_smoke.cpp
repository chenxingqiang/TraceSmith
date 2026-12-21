// Smoke workload for the extended MACA capture: a memset, two kernels, a copy
// and one mcBLAS GEMM, each inside a named operation marker. Build it with the
// MACA compiler and run it under `tools/metax/maca_profile.py record`.
#include <mc_runtime.h>
#include <mcblas/mcblas.h>

#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <vector>

#include <dlfcn.h>

void check(mcError_t error) {
    if (error != mcSuccess) {
        throw std::runtime_error(mcGetErrorString(error));
    }
}

// The collector is preloaded, so its marker functions are looked up at run
// time. Without the collector the markers are no-ops.
uint64_t push(const char* name) {
    auto capture_push =
        (uint64_t (*)(const char*))dlsym(RTLD_DEFAULT, "maca_capture_push");
    return capture_push ? capture_push(name) : 0;
}

void pop(uint64_t id) {
    auto capture_pop = (int (*)(uint64_t))dlsym(RTLD_DEFAULT, "maca_capture_pop");
    if (capture_pop && capture_pop(id)) {
        throw std::runtime_error("marker pop");
    }
}

__global__ void fill(unsigned* p) {
    p[threadIdx.x] = threadIdx.x + 7;
}

int main() {
    try {
        check(mcSetDevice(0));
        mcStream_t s;
        check(mcStreamCreate(&s));
        unsigned* d;
        check(mcMalloc((void**)&d, 1024));
        unsigned h[256];

        // Asynchronous memset, two kernels and a copy on one stream.
        auto outer = push("request \"smoke\"");
        auto io = push("memset + copy + two kernels");
        check(mcMemsetAsync(d, 0, 1024, s));
        fill<<<1, 256, 0, s>>>(d);
        fill<<<1, 256, 0, s>>>(d);
        check(mcMemcpyAsync(h, d, 1024, mcMemcpyDeviceToHost, s));
        pop(io);
        check(mcStreamSynchronize(s));
        for (int i = 0; i < 256; ++i) {
            if (h[i] != unsigned(i + 7)) {
                throw std::runtime_error("arithmetic output");
            }
        }

        mcblasHandle_t handle;
        if (mcblasCreate(&handle) != MCBLAS_STATUS_SUCCESS) {
            throw std::runtime_error("BLAS create");
        }
        mcblasSetStream(handle, s);

        // BF16 inputs filled with 1.0 (0x3f80): a is 2x4096, b is 4096x4096.
        std::vector<uint16_t> a(2 * 4096, 0x3f80), b(4096 * 4096, 0x3f80), c(2 * 4096);
        uint16_t *da, *db, *dc;
        check(mcMalloc((void**)&da, a.size() * 2));
        check(mcMalloc((void**)&db, b.size() * 2));
        check(mcMalloc((void**)&dc, c.size() * 2));
        check(mcMemcpy(da, a.data(), a.size() * 2, mcMemcpyHostToDevice));
        check(mcMemcpy(db, b.data(), b.size() * 2, mcMemcpyHostToDevice));
        check(mcDeviceSynchronize());
        float alpha = 1, beta = 0;

        auto launch = [&]() {
            if (mcblasGemmEx(handle, MCBLAS_OP_T, MCBLAS_OP_N, 4096, 2, 4096, &alpha,
                             db, (macaDataType)14, 4096, da, (macaDataType)14, 4096, &beta,
                             dc, (macaDataType)14, 4096, MCBLAS_COMPUTE_32F,
                             MCBLAS_GEMM_DEFAULT) != MCBLAS_STATUS_SUCCESS) {
                throw std::runtime_error("BLAS launch");
            }
        };

        // The first launch warms up compilation and initialization; only the
        // second one is inside the marker.
        launch();
        check(mcDeviceSynchronize());
        auto gemm = push("mcBLAS M2/N4096/K4096");
        launch();
        pop(gemm);
        check(mcStreamSynchronize(s));

        // Every output element is 4096.0, which is 0x4580 in BF16.
        check(mcMemcpy(c.data(), dc, c.size() * 2, mcMemcpyDeviceToHost));
        for (auto v : c) {
            if (v != 0x4580) {
                throw std::runtime_error("BF16 output");
            }
        }
        pop(outer);

        mcblasDestroy(handle);
        check(mcFree(dc));
        check(mcFree(db));
        check(mcFree(da));
        check(mcFree(d));
        check(mcStreamDestroy(s));
        check(mcDeviceSynchronize());

        // Stop the capture before the runtime is torn down.
        auto capture_stop = (int (*)())dlsym(RTLD_DEFAULT, "maca_capture_stop");
        if (capture_stop && capture_stop()) {
            throw std::runtime_error("capture stop failed");
        }
        std::cout << "capture smoke OK\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
