<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'

const feeds = {
  cpu: 'cpu', memory: 'memory', disk: 'disk', process: 'processes?limit=1', health: 'health',
}
const labels = {
  pending: '等待首次探测', healthy: '正常', failed: '失败',
  unexpected: '响应异常', paused: '巡检暂停', unavailable: '巡检不可用',
}
const data = ref({})
const failures = ref({})
const loading = ref(false)
const date = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })
const gib = value => number.format(value / 1024 ** 3) + ' GiB'
const mib = value => number.format(value / 1024 ** 2) + ' MiB'
let controller

const metrics = computed(() => {
  const { cpu, memory, disk, process } = data.value
  const top = process?.processes?.[0]
  return [
    { key: 'cpu', name: 'CPU', percent: cpu?.used_percentage, time: cpu?.collected_at },
    { key: 'memory', name: '内存', percent: memory?.used_percentage, time: memory?.collected_at,
      detail: memory ? '可用 ' + gib(memory.available_bytes) : '' },
    { key: 'disk', name: '磁盘', percent: disk?.used_percentage, time: disk?.collected_at,
      detail: disk ? disk.path + ' · 可用 ' + gib(disk.free_bytes) : '' },
    { key: 'process', name: '最高进程内存', value: top ? mib(top.rss_bytes) : '',
      time: process?.collected_at, detail: top ? (top.name || '进程') + ' · PID ' + top.pid : '' },
  ]
})

async function refresh() {
  controller?.abort()
  const request = new AbortController()
  controller = request
  loading.value = true
  const results = await Promise.allSettled(Object.values(feeds).map(async path => {
    const url = new URL('../api/monitoring/' + path, window.location.href)
    const response = await fetch(url, { cache: 'no-store', signal: request.signal })
    const payload = await response.json().catch(() => null)
    if (!response.ok || payload == null) throw new Error(payload?.detail || '暂时无法获取')
    return payload
  }))
  if (controller !== request) return
  for (const [index, key] of Object.keys(feeds).entries()) {
    const result = results[index]
    data.value[key] = result.status === 'fulfilled' ? result.value : undefined
    failures.value[key] = result.status === 'rejected' ? result.reason.message : ''
  }
  loading.value = false
}

function probeResult(snapshot) {
  if (snapshot.status_code != null) return 'HTTP ' + snapshot.status_code
  return snapshot.error === 'timeout' ? '请求超时' : '连接失败'
}

onMounted(refresh)
onUnmounted(() => controller?.abort())
</script>

<template>
  <div class="page-heading overview-heading">
    <div>
      <h1>健康概览</h1>
      <p>查看主机资源和各个服务最近一次 HTTP 探测。</p>
    </div>
    <button class="secondary compact" :disabled="loading" @click="refresh">
      {{ loading ? '正在刷新…' : '刷新' }}
    </button>
  </div>

  <section class="overview-grid" aria-label="主机资源">
    <article v-for="metric in metrics" :key="metric.key" class="panel metric-panel">
      <h2>{{ metric.name }}</h2>
      <p v-if="failures[metric.key]" class="subtle">{{ failures[metric.key] }}</p>
      <template v-else-if="metric.time">
        <p class="metric-value">
          {{ metric.percent != null ? number.format(metric.percent) + '%' : metric.value || '—' }}
        </p>
        <progress v-if="metric.percent != null" :value="metric.percent" max="100" :aria-label="metric.name + '使用率'"></progress>
        <p v-if="metric.detail" class="subtle">{{ metric.detail }}</p>
        <time :datetime="metric.time" class="subtle">{{ date.format(new Date(metric.time)) }}</time>
      </template>
      <p v-else class="subtle">正在读取…</p>
    </article>
  </section>

  <section class="panel service-health">
    <h2>HTTP 服务</h2>
    <p v-if="failures.health" class="error" role="alert">{{ failures.health }}</p>
    <p v-else-if="loading && !data.health" class="subtle">正在读取巡检结果…</p>
    <p v-else-if="!data.health?.length" class="subtle">还没有配置 HTTP 健康检查地址。</p>
    <ul v-else class="health-list">
      <li v-for="service in data.health" :key="service.target" class="health-row">
        <strong>{{ service.target }}</strong>
        <span v-if="service.last_check" class="health-result">{{ probeResult(service.last_check) }}</span>
        <span class="status" :data-status="service.status === 'healthy' ? 'succeeded' : service.status">{{ labels[service.status] }}</span>
        <time v-if="service.last_check" :datetime="service.last_check.collected_at" class="health-time">
          {{ date.format(new Date(service.last_check.collected_at)) }}
        </time>
      </li>
    </ul>
  </section>
</template>
