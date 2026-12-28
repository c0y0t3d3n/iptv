#!/usr/bin/python3
import time 
import sys
import os
import signal
import logging
from logging.handlers import QueueHandler
from collections import deque
from urllib.parse import quote, unquote
from html import escape
import asyncio
from aiohttp import web
import json
from iptv import Config, Data, Account

class Tuner:
    '''handler for tuner app'''
    def __init__(self,config,data):
        self.config=config
        self.data=data
        self.procs={}

    async def get_stream(self,request):
        #serve stream URL or stream data
        k=unquote(request.match_info['stream']).replace(' ','_').lower() #plex might feed us /auto/vCHANNEL if loading lineup takes too long.
        logging.debug('stream: %s request %s'%(request.remote, k))
        l=await self.data.get_stream(k)
        if l:
            retry=0
            response=None
            sources=list(l['sources'].keys())
            #get the sources that can provide this stream
            while retry <= self.config.retry:
                try:
                    # use fist source, will be the most available
                    (source,account)=(await self.data.refresh(source_list=sources,check_free=True))[0]
                    logging.debug('stream: %s %s using %s %s',request.remote,k,source,account)
                except: # no sources returned 
                    logging.error('stream: %s no source for %s',request.remote,k)
                    break
                #format the stream URL
                url=self.config.format % (account.info['server_info']['url'], 
                        account.info['server_info']['port'], account.username, account.password, 
                        l['sources'][source])
                direct=request.query.get('direct')
                if direct is None:
                    direct=self.config.direct
                if direct:
                    #redirect client to stream
                    logging.info('stream: %s %s redirected to %s', request.remote, k, url)
                    return web.Response(status=302,headers={'Location':url})
                else:  
                    if not response:
                        logging.info('stream: %s %s started'%(request.remote, k))
                    # remux with ffmpeg
                    args = self.config.cmd % url
                    logging.debug('stream: %s %s exec %s', request.remote, k, args)
                    try:
                        proc = await asyncio.create_subprocess_exec(*args.split(), stdout=asyncio.subprocess.PIPE, limit=self.config.buffer)
                        logging.info('stream: %s %s pid %s for %s', request.remote, k, proc.pid, url)
                        self.procs[proc.pid]=(request.remote,k,args)
                    except Exception as e:
                        #spawn cmd failed
                        logging.exception(e)
                        return response if response else web.Response(status=500,text=str(e))
                    try:
                        if not response: #start stream to client, do not do this on retry
                            response=web.StreamResponse()
                            await response.prepare(request)
                        account.active_conns+=1 #update cached account
                        while True:
                            data = await proc.stdout.read(self.config.buffer)
                            if not data: # end of stream
                                break
                            await response.write(data)
                        rc=await proc.wait()
                        logging.warning('stream: %s %s pid %s exited with %s (retry %s)',request.remote, k, proc.pid, rc, retry)
                        if rc == -9: #stream was killed, do not retry
                            break
                        else: # source dropped or did not start the stream, keep client connected
                            account.fail=True # fail this account (may be full) and try another
                            if rc: # failure starting stream, source may be down
                                retry += 1 #limit retries
                    except OSError: #client dropped, this is the normal exit. 
                        logging.debug('stream: %s %s pid %s disconnected',request.remote, k, proc.pid)
                        break
                    except Exception as e:
                        # we don't know what happened so log it and limit retries
                        logging.exception(e)
                        retry += 1
                    finally:
                        logging.debug('stream: clean up %s %s %s',request.remote,k,proc.pid)
                        try:
                            proc.kill()
                        except:
                            pass #it gone
                        account.active_conns=max(account.active_conns-1,0) #update cached account
                        del self.procs[proc.pid]
            # end request if not retrying
            if response:
                logging.info('stream: %s %s stopped', request.remote, k)
                return response
            else: # stream could not be started
                return web.Response(status=503,text=k) 
        else: # stream key not in lineup
            return web.Response(status=404,text=k)

    async def get_discover(self,request):
        return web.json_response({
                "DeviceID": "TUNER",
                "FriendlyName": "Tuner",
                "TunerCount": self.config.tuner_count,
                'BaseURL':'http://%s:%s'%(self.config.server_ip,self.config.server_port),
                'LineupURL':'http://%s:%s/lineup.json'%(self.config.server_ip,self.config.server_port),
            })

    async def get_lineup_status(self,request):
        return web.json_response({
            'ScanInProgress':0,
            'ScanPossible':1,
            'Source':'Cable'
        })

    async def get_lineup(self,request,flat=False):
        data = await self.data.rescan()
        source = request.query.get('source')
        if source:
            return web.json_response(dict(groups=self.data.groups_cache[source],streams=self.data.streams_cache[source]))
        else:        
            return web.json_response(list(self.data.lineup.values()) if flat else data)

    async def get_config(self,request):
        return web.json_response(await self.config.get_config(**dict((k,int(v)) for k,v in request.query.items())))

    async def get_config_json(self,request):
        return web.Response(text=json.dumps(await self.config.get_config(defaults=False,sources=True),indent=4))

    async def get_sources(self,request):
        config = await self.config.get_config(sources=1)
        return web.json_response(config['sources'])

    async def get_log(self,request):
        log=[]
        while len(LOGQ):
            log.append(LOGQ.popleft().getMessage())
        return web.json_response(log)

    async def get_status(self,request):
        return web.json_response({
            'sources':dict((url,[a.data() for a in self.data.accounts[url]]) for url in self.data.accounts),
            'procs':dict((pid,{'client':p[0], 'stream':p[1], 'cmd':p[2]}) for pid,p in self.procs.items()),
            'sources_ngroups':dict((url,len(s)) for url,s in self.data.groups_cache.items()),
            'sources_nstreams':dict((url,len(s)) for url,s in self.data.streams_cache.items()),
            'sources_cached':max(0,int(self.config.cache+self.data.last_refresh-time.time())),
            'lineup_ngroups':len(self.data.group_lineup) if self.data.lineup else 0,
            'lineup_nstreams':len(self.data.lineup) if self.data.lineup else 0,
            'lineup_cached':max(0,int(self.config.lineup_cache+self.data.last_rescan-time.time())),
            'xmltv_channels':len(self.data.xmltv_cache['channels']) if self.data.xmltv_cache else 0,
            'xmltv_programs': len(
                
                self.data.xmltv_cache['programs']) if self.data.xmltv_cache else 0
        })

    async def rescan(self,*args):
        await self.data.rescan(force_rescan=True)
        return web.Response()

    async def post_status(self,request):
        params=await request.post()
        if params.get('rescan'):
            return await self.rescan() #force full rescan
        pid=params.get('kill')
        if pid:
            pid=int(pid)
            if pid in self.procs:
                os.kill(pid,signal.SIGKILL)
        return web.Response()

    async def post_config(self,request):
        params=await request.post()
        # key=value
        # remove=1 key=value
        try:
            if 'config' in params:
                await self.config.save_config(params['config'])
            else:
                await self.config.update(**dict((k,v if len(v) else None) for k,v in params.items()))
            await self.data.rescan() #rebuild lineup only
        except Exception as e:
                logging.exception(e)
                return web.Response(text=str(e),status=400)
        return web.Response()

    async def post_sources(self,request):
        params=await request.post()
        # add=url/hash was submitted, add account and rescan
        # remove=url&username=username&password=password
        # set=url&priority=pri&disabled=0/1
        try:
            if 'add' in params:
                await self.config.add_account(**params)
            elif 'remove' in params:
                await self.config.remove_account(**params)
            elif 'update' in params:
                await self.config.update_source(**params)
        except Exception as e:
                logging.exception(e)
                return web.Response(text=str(e),status=400)
        return web.Response()

    async def get_m3u(self,request):
        lineup = await self.data.rescan()
        return web.Response(text='\n'.join(await self.data.build_m3u(self.data.lineup))) if lineup else web.Response(status=503)

    async def get_xmltv(self,request):
        xmltv = await self.data.rescan(get_xmltv=True)
        return web.Response(text=xmltv, content_type='application/xml') if xmltv else web.Response(status=503)

    #return path routing table
    def routes(self):
        return [
            web.get('/stream/{stream}',self.get_stream),
            web.get('/auto/v{stream}',self.get_stream),
            web.get('/m3u',self.get_m3u),
            web.get('/xmltv',self.get_xmltv),
            web.get('/discover.json',self.get_discover),
            web.get('/lineup_status.json',self.get_lineup_status),
            web.get('/lineup.json',lambda request: self.get_lineup(request,flat=True)),
            web.get('/lineup',self.get_lineup),
            web.get('/log',self.get_log),
            web.get('/sources',self.get_sources),
            web.get('/config.json', self.get_config_json),
            web.get('/config',self.get_config),
            web.get('/status',self.get_status),
            web.get('/',lambda request: web.FileResponse('index.html')),
            web.post('/lineup.post',self.rescan),
            web.post('/status',self.post_status),
            web.post('/config', self.post_config),
            web.post('/sources',self.post_sources),
         ]


class LogQ(deque):
   '''leaky queue that drops oldest items for the logs page'''
   def put_nowait(self, item, **kwargs):
        self.append(item)


#add the tuner args to the config def
Config.args.update( dict(
        server_ip=(str,'localhost'),
        server_listen_ip=(str,''),
        server_port=(int,5004),
        verbose=(bool,False),
        tuner_count=(int,4),
        cmd=(str,'ffmpeg -hide_banner -loglevel error -user_agent tuner -i %s -c copy -copyts -f mpegts pipe:1'),
        direct=(bool,False),
        buffer=(int,1024*1024), #buffer size for streaming
        auto_recache=(bool,False)
))

auto_recache_lock=asyncio.Lock()
async def timer(config,data):
    # auto recache disabled if last=0 so set to 1 for initial caching
    if config.lineup_cache:
        data.last_rescan=1
    if config.cache:
        data.last_refresh=1
    while True:
        if config.auto_recache and config.sources:
            async with auto_recache_lock:
                if config.lineup_cache and data.last_rescan and data.last_rescan + config.lineup_cache < time.time():
                    logging.info('auto rescan')
                    await data.rescan()
                if config.cache and data.last_refresh and data.last_refresh + data.config.cache < time.time():
                    logging.info('auto refresh')
                    await data.refresh()
        await asyncio.sleep(1)

async def setup(config_file=None):
    global LOGQ
    #init config
    config=Config(config_file)
    await config.reload()
    env = await config.get_config()
    #init logging
    LOGQ=LogQ(maxlen=config.logdepth)
    logging.basicConfig(level=int(config.loglevel), 
                        format='%(asctime)s %(levelname)s:%(message)s', 
                        handlers=[logging.StreamHandler(),QueueHandler(LOGQ)])
    for k,v in env.items():
        logging.debug('%s=%s',k,v)
    # init datastore
    data=Data(config)
    return config,data

def main(*args):
    loop=asyncio.new_event_loop()
    # setup config and data
    config,data=asyncio.run(setup(*args))
    # setup background refresh loop
    loop.create_task(timer(config,data))
    # setup app
    tuner = Tuner(config,data)
    app = web.Application() 
    app.add_routes(tuner.routes())
    # start server
    web.run_app(app,
                host=config.server_listen_ip if config.server_listen_ip else config.server_ip, 
                port=config.server_port, 
                access_log=logging.getLogger('aiohttp.access') if config.verbose else None,
                loop=loop
            )
if __name__ == '__main__':
    main(*sys.argv[1:])
