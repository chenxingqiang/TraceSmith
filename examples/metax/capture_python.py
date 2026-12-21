"""PyTorch workload with nested operation markers for the extended MACA capture.

Run it under `tools/metax/maca_profile.py record` with `integrations/maca/python`
on PYTHONPATH.
"""

import torch
from maca_capture import operation, stop_capture

torch.set_num_threads(4)
torch.cuda.set_device(0)
a = torch.ones((2, 4096), dtype=torch.bfloat16, device='cuda')
b = torch.ones((4096, 4096), dtype=torch.bfloat16, device='cuda')

# Warm up outside the markers.
out = a @ b
torch.cuda.synchronize()

with operation('python request'):
    with operation('torch.mm / logical GEMM'):
        out = a @ b
    # The synchronization is outside the GEMM marker on purpose: the kernel is
    # attributed to the marker by correlation ID, not by time overlap.
    torch.cuda.synchronize()
    with operation('result D2H'):
        actual = out.cpu()
    assert torch.all(actual == 4096).item()

torch.cuda.synchronize()
stop_capture()
print('Python capture OK')
