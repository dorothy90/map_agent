import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { listSessions } from '@/api/sessions'
import { $sessions, $sessionsLoadError } from '@/store/session'
import { useWebSessionList } from './use-web-session-list'

vi.mock('@/api/sessions', () => ({listSessions: vi.fn()}))
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.useRealTimers() })

it('recovers the sidebar after a temporary list failure without a manual refresh', async () => {
  vi.useFakeTimers()
  const page = {sessions: [], total: 0, limit: 40, offset: 0}
  vi.mocked(listSessions).mockRejectedValueOnce(Object.assign(new Error(), {status: 500})).mockResolvedValue(page)
  const hook = renderHook(useWebSessionList)
  await act(() => hook.result.current.refreshSessions())
  await act(() => vi.advanceTimersByTimeAsync(5000))
  expect(listSessions).toHaveBeenCalledTimes(2)
  expect($sessionsLoadError.get()).toBe(false)
  expect($sessions.get()).toEqual([])
})

it('does not retry a denied request or leave timers behind when unmounted', async () => {
  vi.useFakeTimers()
  vi.mocked(listSessions).mockRejectedValueOnce(Object.assign(new Error(), {status: 403}))
    .mockRejectedValueOnce(new TypeError('Network error'))
  const hook = renderHook(useWebSessionList)
  await act(() => hook.result.current.refreshSessions())
  await act(() => vi.advanceTimersByTimeAsync(60000))
  expect(listSessions).toHaveBeenCalledTimes(1)
  await act(() => hook.result.current.refreshSessions())
  hook.unmount()
  await vi.advanceTimersByTimeAsync(60000)
  expect(listSessions).toHaveBeenCalledTimes(2)
})

it('recovers when connectivity returns after the automatic retries have ended', async () => {
  vi.useFakeTimers()
  vi.mocked(listSessions).mockRejectedValue(new TypeError('Network error'))
  const hook = renderHook(useWebSessionList)
  await act(() => hook.result.current.refreshSessions())
  await act(() => vi.advanceTimersByTimeAsync(60000))
  expect(listSessions).toHaveBeenCalledTimes(4)
  expect($sessionsLoadError.get()).toBe(true)
  vi.mocked(listSessions).mockResolvedValue({sessions: [], total: 0, limit: 40, offset: 0})
  await act(async () => { window.dispatchEvent(new Event('online')) })
  expect($sessionsLoadError.get()).toBe(false)
})

it('reads original sidebar sessions from the owner after the ready ping', async () => {
 const {WebHostAdapter}=await import('../platform/web-host')
 const host=new WebHostAdapter({rpcMode:'authority',location:{href:'http://localhost/'},reconnect:false})
 const request=vi.spyOn(host.gateway,'request').mockImplementation(async (method,params) => {
  if(method==='session.list' && params?.limit===1) {host.originalGateway=true;return {}}
  return {sessions:params?.scope==='live'
   ? [{session_id:'a',title:'Native',started_at:2,running:true}]
   : [{session_id:'a',title:'Native',started_at:2},{session_id:'b',title:'Stored',started_at:1}]}
 })
 const hook=renderHook(() => useWebSessionList(host))
 await act(() => hook.result.current.refreshSessions())
 expect(listSessions).not.toHaveBeenCalled()
 expect(request.mock.calls[0][0]).toBe('session.list')
 expect($sessions.get().map(row => row.id)).toEqual(['a','b'])
 expect($sessionsLoadError.get()).toBe(false)
 host.close()
})

it('keeps live row state and exposes another page when combined native feeds exceed the limit', async () => {
 const {WebHostAdapter}=await import('../platform/web-host')
 const {originalSessionList}=await import('./use-web-session-list')
 const host=new WebHostAdapter({rpcMode:'authority',location:{href:'http://localhost/'},reconnect:false})
 vi.spyOn(host.gateway,'request').mockImplementation(async (_method,params) => ({sessions:[
  {session_id:'same',started_at:100,running:params?.scope==='live'},
  ...Array.from({length:29},(_,i) => ({session_id:String(params?.scope)+i,started_at:50-i}))
 ]}))
 const result=await originalSessionList(host,40)
 expect(result.sessions).toHaveLength(40)
 expect(result.sessions[0]).toMatchObject({id:'same',is_active:true})
 expect(result.hasMore).toBe(true)
 host.close()
})

it('does not read the old REST list when the server mode handshake fails', async () => {
 const {WebHostAdapter}=await import('../platform/web-host')
 const host=new WebHostAdapter({rpcMode:'authority',location:{href:'http://localhost/'},reconnect:false})
 vi.spyOn(host.gateway,'request').mockRejectedValue(new Error('not ready'))
 const hook=renderHook(() => useWebSessionList(host))
 await act(() => hook.result.current.refreshSessions())
 expect(listSessions).not.toHaveBeenCalled()
 expect($sessionsLoadError.get()).toBe(true)
 host.close()
})
