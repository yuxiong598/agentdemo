import { onMounted, onUnmounted, ref } from 'vue'

const taskIdPattern = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i

function endpoint(path) {
  return new URL('../api/diagnosis' + path, window.location.href)
}

async function readResponse(response) {
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = typeof data?.detail === 'string' ? data.detail : null
    throw new Error(detail || '请求失败（HTTP ' + response.status + '）。')
  }
  return data
}

export function useDiagnosis() {
  const question = ref('')
  const lookupId = ref('')
  const openedId = ref('')
  const task = ref(null)
  const findingTask = ref(false)
  const submitting = ref(false)
  const taskError = ref('')
  const submitError = ref('')
  const streamState = ref('')
  let revision = 0
  let stream = null
  let detailRequest = null
  let submitRequest = null

  function stopReading() {
    stream?.close()
    stream = null
    detailRequest?.abort()
  }

  function startStream(id, version, after) {
    const url = endpoint('/' + id + '/events')
    url.searchParams.set('after', String(after))
    const source = new EventSource(url)
    stream = source
    streamState.value = 'connecting'
    source.onopen = () => {
      if (version === revision) streamState.value = 'live'
    }
    source.onerror = () => {
      if (version === revision) {
        streamState.value = source.readyState === EventSource.CLOSED ? 'offline' : 'retrying'
      }
    }
    source.addEventListener('task_event', (message) => {
      if (version !== revision) return
      const event = JSON.parse(message.data)
      if (event.sequence > (task.value.events.at(-1)?.sequence ?? 0)) {
        task.value.events.push(event)
      }
    })
    source.addEventListener('stream_end', () => {
      source.close()
      if (version === revision) openTask(id, { updateUrl: false, keepTask: true })
    })
  }

  async function openTask(rawId, { updateUrl = true, keepTask = false } = {}) {
    const id = rawId.trim().toLowerCase()
    if (id && !taskIdPattern.test(id)) {
      taskError.value = '请输入完整的任务 ID。'
      return
    }

    const version = ++revision
    stopReading()
    taskError.value = ''
    lookupId.value = id
    openedId.value = id
    if (!keepTask) task.value = null
    findingTask.value = Boolean(id)
    streamState.value = ''

    if (updateUrl && id) {
      const url = new URL(window.location.href)
      if (url.searchParams.get('task') !== id) {
        url.searchParams.set('task', id)
        window.history.pushState(null, '', url)
      }
    }
    if (!id) return

    detailRequest = new AbortController()
    try {
      const response = await fetch(endpoint('/' + id), { cache: 'no-store', signal: detailRequest.signal })
      const detail = await readResponse(response)
      if (version !== revision) return
      task.value = detail
      if (detail.status === 'running') {
        startStream(id, version, detail.events.at(-1)?.sequence ?? 0)
      }
    } catch (error) {
      if (version === revision && error.name !== 'AbortError') taskError.value = error.message
    } finally {
      if (version === revision) findingTask.value = false
    }
  }

  async function submit() {
    const text = question.value.trim()
    if (!text || submitting.value) return
    submitError.value = ''
    submitting.value = true
    submitRequest = new AbortController()
    try {
      const response = await fetch(endpoint('/tasks'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: text }),
        signal: submitRequest.signal,
      })
      const accepted = await readResponse(response)
      await openTask(accepted.task_id)
    } catch (error) {
      if (error.name !== 'AbortError') submitError.value = error.message
    } finally {
      submitting.value = false
    }
  }

  function readLocation() {
    const id = new URL(window.location.href).searchParams.get('task') || ''
    lookupId.value = id
    openTask(id, { updateUrl: false })
  }

  onMounted(() => {
    window.addEventListener('popstate', readLocation)
    readLocation()
  })
  onUnmounted(() => {
    window.removeEventListener('popstate', readLocation)
    revision++
    stopReading()
    submitRequest?.abort()
  })

  return {
    question, lookupId, openedId, task, findingTask, submitting,
    taskError, submitError, streamState, openTask, submit,
  }
}
