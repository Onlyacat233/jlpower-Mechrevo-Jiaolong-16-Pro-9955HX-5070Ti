#!/bin/sh
# 放宽 NVIDIA 着色器磁盘缓存上限至 10 GiB，避免多款大型 3A 游戏反复重编译掉帧
export __GL_SHADER_DISK_CACHE=1
export __GL_SHADER_DISK_CACHE_SIZE=10737418240
export __GL_SHADER_DISK_CACHE_SKIP_CLEANUP=1
