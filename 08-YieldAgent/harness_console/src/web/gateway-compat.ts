import { JsonRpcGatewayClient, JsonRpcGatewayError } from '@hermes/shared'
import type { WebHostAdapter } from '../platform/web-host'

// harness/gateway/session_rpc.py:228-240 rejects the presence of authority
// unavailable fields, even defaults. Upstream session-create-request.ts's
// DROPPABLE_CREATE_FIELDS only retries a different, code-4000 validation error.
// canonical-protocol.ts:500-530 also turns Desktop fast:false into tier 'normal'.
// Only these inert defaults are omitted; explicit model/tools/cwd/tier survive.
const CREATE_DEFAULTS: Record<string, readonly unknown[]> = {
 service_tier: ['normal', '', null, undefined],
 cwd_explicit: [false, '', null, undefined],
 fast: [false],
}
const installed = new WeakSet<WebHostAdapter>()

/** Apply once to this web authority host, before its hooks register the gateway. */
export function withWebGatewayCompat(host:WebHostAdapter):WebHostAdapter {
 if(host.rpcMode!=='authority' || installed.has(host)) return host
 const request=host.gateway.request.bind(host.gateway)
 const mutations=new Map<string,Promise<Record<string,unknown>>>()
 const rawRequest=JsonRpcGatewayClient.prototype.request.bind(host.gateway)
 host.gateway.request=((...args:Parameters<typeof request>) => {
  const [method,params]=args
   const begin=Date.now(),budget=args[2] ?? 30_000
   const remaining=() => {
    args[3]?.throwIfAborted()
    if(budget<=0) return 0
    const value=budget-(Date.now()-begin)
    if(value<=0) throw new Error('Gateway request timed out')
    return value
   }
  if(host.originalGateway===null && ['session.create','session.title','session.archive','session.delete','session.set_hidden'].includes(method)) {
   return request('session.list',{limit:1},remaining(),args[3]).then(() => {
    if(host.originalGateway===null) host.originalGateway=false
    return host.gateway.request(method,params,remaining(),args[3])
   })
  }
  if(host.originalGateway && method==='session.create' && params?.profile==='default') {
   args[1]={...params};delete args[1]!.profile
  }
  if(host.originalGateway && ['session.title','session.archive'].includes(method)) {
   if(method==='session.title' && params?.title===undefined) return request('session.info',{session_id:params?.session_id},args[2],args[3])
   return request('session.resume',{session_id:params?.session_id},remaining(),args[3]).then(() => request(method,params,remaining(),args[3]))
  }
  if(host.originalGateway && ['session.delete','session.set_hidden'].includes(method)) {
   const operation=method==='session.delete' ? 'delete' : 'sidebar'
   const payload=operation==='delete' ? {} : {hidden:params?.hidden}
   const key=JSON.stringify([params?.session_id,operation,payload])
   let prepared=mutations.get(key)
   if(!prepared) {
    prepared=request('session.resume',{session_id:params?.session_id},remaining(),args[3]).then((snapshot:unknown) => {
     const state=snapshot as {revision:number;execution_generation:number}
     return {session_id:params?.session_id,request_id:crypto.randomUUID(),expected_revision:state.revision,
      expected_generation:state.execution_generation,operation,payload}
    })
    mutations.set(key,prepared)
    prepared.catch(() => {if(mutations.get(key)===prepared) mutations.delete(key)})
   }
   return prepared.then(value => request('session.mutate',value,remaining(),args[3])).then(result => {
    if(mutations.get(key)===prepared) mutations.delete(key)
    return result
   },error => {
    if(error instanceof JsonRpcGatewayError && mutations.get(key)===prepared) mutations.delete(key)
    throw error
   }) as ReturnType<typeof request>
  }
  // Yield session management uses stored IDs and the legacy-shaped authority schemas.
  if(!host.originalGateway && ['session.title','session.archive','session.delete','session.set_hidden'].includes(method)) return rawRequest(...args)
  let normalized=args[1]
  if(method==='session.create' && normalized) {
   for(const [field,defaults] of Object.entries(CREATE_DEFAULTS)) {
    // An explicit normal tier overrides fast:true upstream; retain that intent.
    if(field==='service_tier' && params?.fast===true && params.service_tier==='normal') continue
    if(Object.hasOwn(normalized,field) && defaults.includes(normalized[field])) {
     if(normalized===params) normalized={...params}
     delete normalized![field]
    }
   }
  }
  if(normalized!==params) args[1]=normalized
  return request(...args)
 }) as typeof host.gateway.request
 installed.add(host)
 return host
}
