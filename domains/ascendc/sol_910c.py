"""Cold, fully fused boundary traffic for a single Ascend 910C compute die."""

DIE_BANDWIDTH_BPS = 1.6e12
BANDWIDTH_SOURCE = "https://arxiv.org/html/2506.12708v2#S3.SS3.SSS1 (910C HBM bandwidth per die)"


def fused_memory(input_bytes, output_bytes):
    """Model one HBM transfer per external input/output; intermediate tensors stay on chip."""
    fused_bytes = input_bytes + output_bytes
    memory_us = 1e6 * fused_bytes / DIE_BANDWIDTH_BPS
    return dict(bound_kind="memory_only", bound_source=BANDWIDTH_SOURCE + "; cold fully fused inputs and outputs",
                fused_input_bytes=input_bytes, fused_output_bytes=output_bytes, fused_bytes=fused_bytes,
                bandwidth_bytes_per_s=DIE_BANDWIDTH_BPS, memory_lower_bound_us=memory_us, t_sol_us=memory_us)


def gemm_profile(fields):
    """Eq. 1 inputs for the fixed dense FP16 GEMM at the SDK's nominal Cube clock."""
    if (fields["soc_version"] != "Ascend910_9382" or int(fields["cube_core_cnt"]) != 24
            or int(fields["vector_core_cnt"]) != 48 or int(fields["memory_size"]) != 64 << 30):
        raise ValueError("GEMM roofline expects one 9382 die")
    t, n, k = 4096, 5120, 5120
    cube_ops = 2 * int(fields["cube_m_size"]) * int(fields["cube_n_size"]) * int(fields["cube_k_size"])
    peak = cube_ops * int(fields["cube_core_cnt"]) * int(fields["cube_freq"]) * 1e6
    return dict(operator="fp16_gemm", cases=["t4096_n5120_k5120"], sku="9382", reference="torch.mm",
                protocol_id="gemm-cold-3x50-v1", flops=2*t*n*k, fused_bytes=2*(t*k + k*n + t*n),
                peak_flops_per_s=peak, bandwidth_bytes_per_s=DIE_BANDWIDTH_BPS,
                workload_source="Frozen FP16 GEMM A[T,K] @ B[K,N] -> C[T,N]; one FMA counts as two FLOPs",
                compute_source="Ascend910_9382.ini [SoCInfo, AICoreSpec]; dense FP16 Cube tiles per nominal cycle",
                memory_source=BANDWIDTH_SOURCE)
