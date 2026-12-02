/* Opt vLLM CuMem allocations into POSIX export on non-fabric devices. */
#define _GNU_SOURCE
#include <cuda.h>
#include <dlfcn.h>
#include <string.h>

CUresult cuMemCreate(CUmemGenericAllocationHandle *handle, size_t size,
                     const CUmemAllocationProp *props, unsigned long long flags) {
    CUresult (*create)(CUmemGenericAllocationHandle *, size_t,
                       const CUmemAllocationProp *, unsigned long long) =
        dlsym(RTLD_NEXT, "cuMemCreate");
    if (!create) {
        void *driver = dlopen("libcuda.so.1", RTLD_LAZY | RTLD_NOLOAD);
        if (driver) {
            create = dlsym(driver, "cuMemCreate");
            dlclose(driver);
        }
    }
    if (!create) {
        return CUDA_ERROR_NOT_INITIALIZED;
    }

    Dl_info caller;
    if (props && props->requestedHandleTypes == CU_MEM_HANDLE_TYPE_NONE &&
        dladdr(__builtin_return_address(0), &caller) &&
        caller.dli_fname && strstr(caller.dli_fname, "/cumem_allocator.")) {
        CUmemAllocationProp exportable = *props;
        exportable.requestedHandleTypes = CU_MEM_HANDLE_TYPE_POSIX_FILE_DESCRIPTOR;
        return create(handle, size, &exportable, flags);
    }
    return create(handle, size, props, flags);
}
