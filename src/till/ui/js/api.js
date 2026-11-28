/** The local HTTP API. Every failure is an ApiError with the backend's error code. */

export class ApiError extends Error {
  /** `code` is the backend's `error`, or `network` when the backend did not answer. */
  constructor(code, body = {}) {
    super(code)
    this.code = code
    this.body = body
  }
}

async function request(method, path, body, token) {
  const headers = {}
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (token) headers.Authorization = `Bearer ${token}`
  let response
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  } catch {
    throw new ApiError('network')
  }
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new ApiError(data.error ?? 'unknown', data)
  return data
}

export const get = (path, token) => request('GET', path, undefined, token)
export const put = (path, body) => request('PUT', path, body)
export const del = (path, token) => request('DELETE', path, undefined, token)
export const post = (path, body, token) => request('POST', path, body, token)
