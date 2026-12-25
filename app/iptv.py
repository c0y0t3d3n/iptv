#!/usr/bin/python3
import sys
import os
import time
from datetime import datetime
import logging
import re
import random
import json
from urllib.parse import quote, urlsplit, urljoin, parse_qs
from io import StringIO, BytesIO
import xmltv
import asyncio
from aiohttp import ClientSession, ClientTimeout, ContentTypeError

def upper(s):
    global UPPER
    if UPPER: 
        return s.upper() if s else ''
    else: 
        return s if s else ''

def parse_url(text):
    #just a url user pass line
    if ' ' in text:
        info=text.split()[:3]
    else:
        #probably a http://host:port/get.php?username=...&password=...&... URL
        try:
            parts=urlsplit(text.strip())
            url=parts.scheme+'://'+parts.netloc
            params=parse_qs(parts.query)
            info=url,params['username'][0],params['password'][0]
        except Exception as e:
            logging.warning('%s parsing %s',e,text)      
            info=None
    return info  

class Config:
    '''store for config'''
    #variable we accept=(type to cast to,default value)
    args=dict(
        loglevel=(int,logging.INFO),
        logdepth=(int,100),
        upper=(bool,True),
        timeout=(int,0),
        delay=(int,0),
        retry=(int,0),
        cache=(int,0),
        lineup_cache=(int,86400),
        min_sources=(int,0),
        auto_map=(bool,True),
        auto_rename=(int,1),
        group_rename=(list,[]),
        groups=(list,[]),
        streams=(list,[]),
        streams_exclude=(list,[]),
        rename=(list,[]),
        replace=(list,[]),
        map=(list,[]),
        order=(list,[]),
        user_agent=(str,''),
        format=(str,'http://%s:%s/%s/%s/%s'),
        sources=(dict,{})
    )
    '''
    sources are { url : 
                    {
                        disabled: bool,
                        priority: int,
                        accounts: 
                            [
                                {   username: username,
                                    password: password,
                                }
                            ]
                    }
                } 
    '''

    def __init__(self,config_file=None):
        self.config_file=config_file
        self.lock=asyncio.Lock()
        self.__config={} #config from JSON, not active config

    async def reload(self):
        '''read, build, and return config'''
        async with self.lock:
            self.config={}
            #config from json in file
            if self.config_file:
                try:
                    with open(self.config_file) as f:
                        self.__config=json.load(f)
                except Exception as e:
                    logging.error('config: %s reading %s',e,self.config_file)
            #build config from file and args
            for k,(t,d) in self.args.items():
                try:
                    #priorirty is env > config > default
                    setattr(self,k,t(os.getenv(k.upper(),self.__config.get(k,d))))
                except Exception as e:
                    logging.warning('config: %s parsing %s',e,k)

            #set global uppercasing and handle uppercasing of list values
            global UPPER
            UPPER=self.upper
            for k,(t,d) in self.args.items():
                if t is list:
                    setattr(self,k,[upper(v) for v in getattr(self,k)])

            #clean up sources with no accounts
            for url in list(self.sources.keys()):
                if not self.sources[url].get('accounts',[]):
                    del self.sources[url]
            
    async def get_config(self,sources=False,defaults=True):
        #get the built config
        async with self.lock:
            return dict(
                (e,getattr(self,e,None)) for e in self.args \
                if (sources or e!='sources') and (defaults or e in self.__config)
            )
    
    async def save_config(self,config_json):
        #validate json and save config
        self.__config=json.loads(config_json)
        async with self.lock:
            logging.info('config: saved')
            self.write()

    async def update(self,remove=False,**kwargs):
        async with self.lock:
            for k,v in kwargs.items():
                #update value or add/remove from list in the config, write json
                t=self.args.get(k,[None])[0] #get type from args
                if t is not dict: #don't let this mess with sources dict
                    if t is list:
                        if remove:
                            self.__config.setdefault(k,[]).remove(v)
                            logging.info('config: removed %s from %s',v,k)
                        else:
                            self.__config.setdefault(k,[]).append(v)
                            logging.info('config: added %s to %s',v,k)
                    elif t:
                        if v is None:
                            if k in self.__config:
                                del self.__config[k]
                                logging.info('config: deleted %s',k)
                        else:
                            if t is bool and type(v) is str:
                                v=int(v) #str to int before cast to bool
                            self.__config[k]=t(v)
                            logging.info('config: set %s=%s',k,v)
            self.write()

    async def get_accounts(self,limit=True):
        #return {url:account objects} for enabled sources
        async with self.lock:
            accounts={}
            #sort sources by priority when building source:accounts dict
            for url,source in sorted(self.sources.items(),key=lambda i:i[1].get('priority',0),reverse=True):
                if not source.get('disabled'):
                    #first shuffle the accounts, then sort the ones with known free slots first, then limit to the number to check
                    accts=[a for a in source.get('accounts',[]) if 'disabled' not in a]
                    random.shuffle(accts)
                    check=source.get('check')
                    accts=sorted(accts,key=lambda a:a.get('available',0),reverse=True)[:check if limit and check else None]
                    for account in accts:
                        try:
                            accounts.setdefault(url,[]).append(Account(username=account['username'],password=account['password'],priority=source.get('priority',0)))
                        except Exception as e:
                            logging.warning('config: %s on %s account %s',e,account)
            return accounts

    async def update_source(self,update=None,disabled=None,priority=None,check=None,username=None,password=None):
        # set the disabled flag of an account
        if username:
            return await self.update_account(source=update,username=username,password=password,disabled=disabled)
        # set the disabled flag or priority of a source
        async with self.lock:
            s=self.sources[update]
            if disabled is not None:
                s['disabled']=bool(int(disabled))
            if priority is not None:
                s['priority']=int(priority)
            if check is not None:
                s['check']=int(check) if check else 0
            logging.debug('config: set %s disabled=%s priority=%s check=%s',update,s['disabled'],s['priority'],s['check'])
            #update sources in JSON config and save
            self.__config['sources']=self.sources.copy()
            self.write()

    async def add_account(self,add=None,username=None,password=None):
        add=add.splitlines()
        for a in add:
            try:
                a=a.strip()
                if not username or not password:
                    a,username,password=parse_url(a)
                if a:
                    async with self.lock:
                        self.sources.setdefault(a,{'priority':0,'disabled':False,'check':0,'accounts':[]})['accounts'].append(
                            {
                                'username':username,
                                'password':password
                            }
                        )
                        logging.info('config: added %s %s %s',a,username,password)
            except Exception as e:
                logging.warning('config: %s parsing %s',e,a)
            username=password=None
            #update sources in JSON config and save
        self.__config['sources']=self.sources.copy()
        self.write()

    async def remove_account(self,remove=None,username=None,password=None):
        async with self.lock:
            accounts=self.sources[remove]['accounts']
            for i,a in enumerate(accounts):
                if a['username']==username and a['password']==password:
                    accounts.pop(i)
                    logging.info('config: removed %s %s %s',remove,username,password)
                    break
            #update sources in JSON config and save
            self.__config['sources']=self.sources.copy()
            self.write()

    async def update_account(self,source=None,username=None,password=None,disabled=None,available=None):
        async with self.lock:
            accounts=self.sources[source]['accounts']
            for a in accounts:
                if a['username']==username and a['password']==password:
                    if disabled is not None:
                        #set or clear disabled flag
                        if int(disabled):
                            a['disabled']=True
                            if 'available' in a:
                                del a['available']
                        elif 'disabled' in a:
                            del a['disabled']
                    if available is not None:
                        a['available']=available
                    logging.debug('config: set %s %s %s disabled=%s available=%s',source,username,password,disabled,available)
                    break
            self.__config['sources']=self.sources.copy()
            self.write()

    def write(self):
        # write the saved config to JSON
        # call reload() after writing to read and apply the changes
        with open(self.config_file,'w') as f:
            json.dump(self.__config,f,indent=4)


class Account:
    '''struct for xtream codes account and status'''
    def __init__(self,username,password,priority=0,active_conns=0,max_conns=0,status=None,expires=None,info={},source=None,disabled=False):
        self.username=username
        self.password=password
        self.priority=priority
        self.active_conns=int(active_conns) if active_conns else 0
        self.max_conns=int(max_conns) if max_conns else 0
        self.status=status
        self.expires=datetime.fromtimestamp(int(expires)) if expires else None
        self.info=info
        self.source=source
        self.in_use=0
        self.fail=False

    def active(self):
        return str(self.status).lower()=='active'

    def available(self):
        return max(0,0 if self.fail else self.max_conns-(self.active_conns+self.in_use))

    def data(self):
        return dict(
            username=self.username,
            password=self.password,
            priority=self.priority,
            active_conns=self.active_conns+self.in_use,
            max_conns=self.max_conns,
            status='failed' if self.fail else 'in use' if self.in_use else self.status.lower(),
            expires=str(self.expires),
            info=self.info,
            source=self.source
        )

    def __repr__(self):
        return str(list(self.data().values()))


class Data:
    '''data store for accounts, lineup, and EPG'''
    def __init__(self,config):
        self.config=config
        self.last_refresh=0
        self.last_rescan=0
        self.xmltv_cache=None
        self.accounts_lock=asyncio.Lock()
        self.lineup_lock=asyncio.Lock()
        self.xmltv_lock=asyncio.Lock()
        self.accounts={}
        self.lineup={}
        self.streams_cache={}
        self.groups_cache={}

    async def xtream_request(self,url,a,action=None,path='player_api.php',raw=False):
        # xtream codes API requests
        headers={}
        if self.config.user_agent:
            headers['User-Agent']=self.config.user_agent
        params={'username':a.username,'password':a.password}
        if action:
            params.update(action=action)
        timeout=ClientTimeout(sock_connect=self.config.timeout,sock_read=self.config.timeout) if self.config.timeout else None
        async with ClientSession(timeout=timeout) as s:
            async with s.get(urljoin(url,path),params=params,headers=headers) as r:
                return await r.text() if raw else await r.json()

    async def check_acct(self,url,a):
        # get server and account info
        info=None
        try:
            info=await self.xtream_request(url,a)
            await asyncio.sleep(self.config.delay)
            return Account(
                a.username, a.password, a.priority,
                info['user_info']['active_cons'], 
                info['user_info']['max_connections'], 
                info['user_info']['status'], 
                info['user_info']['exp_date'], 
                info, url
            )
        except Exception as e:
            # got a status code, treat as a permanent failure as some sources do this for bad accounts
            if type(e) is ContentTypeError:
                info=dict(status=e.status)
            # if account is not valid info will not parse so return 0/0 slots available and raw info
            logging.warning('refresh: %s checking %s %s %s',e,url,a.username,a.password)
            return Account(a.username,a.password,a.priority,None,None,str(info) if info else str(e),None,info)
            
    async def refresh(self,accounts=None,force_refresh=False,source_list=None,check_free=False,limit=True,num_accounts=1):
        #refresh status of accounts in config (or passed in accounts) if not cached (or force_refresh=True)
        #if limit=False, ignore limit to check per source
        #return (source,account) tuples (limited to sources in source_list if set)
        #accounts will be excluded if not active, and excluded if no free slots and check_free=True
        #returns num_accounts per source, set to None for all
        async with self.accounts_lock:
            retry=0
            while retry <= self.config.retry:
                sources=[]
                if force_refresh or not self.last_refresh or self.last_refresh + self.config.cache < time.time():
                    self.last_refresh=0
                    if accounts is None: #if no list passed use config accounts
                        accounts=await self.config.get_accounts(limit=limit)
                    self.accounts={}
                    # check enabled accounts and return map of source to accounts sorted by free slots
                    for url,accts in accounts.items():
                        logging.info('refresh: %s',url)
                        for a in accts:
                            ra=await self.check_acct(url,a)
                            logging.debug('refresh: %s',ra.info)
                            self.accounts.setdefault(url,[]).append(ra)
                            if ra.info: #account info was fetched (did not timeout)
                                if not ra.active(): #accountis not active, disable it.
                                    await self.config.update_account(source=url,username=ra.username,password=ra.password,disabled=True)
                                else: #save slots available for future selection preference
                                    await self.config.update_account(source=url,username=ra.username,password=ra.password,available=ra.available())
                    self.last_refresh=time.time()
                else:
                    logging.debug('refresh: accounts cached for %ss',int(self.config.cache+self.last_refresh-time.time()))
                #always sort accounts to put active most free slots first (may change while cached)
                for accts in self.accounts.values():
                    accts.sort(key=lambda a:(a.active(), a.available()), reverse=True)
                # return list of url, acct by highest priority and most free slots (if url in source list)
                # sources will be sorted by priority, accounts will be sorted by most avaialble
                for url,accts in self.accounts.items():
                    if source_list and url not in source_list:
                        continue
                    # select accounts that are available and have free slots if check_free
                    sources.extend([(url,a) for a in accts if a.active() and not check_free or a.available()>0][:num_accounts])
                if not sources:
                    logging.warning('select: no sources available (retry %s)',retry)
                else:
                    #sort final list by highest pri, most available
                    sources.sort(key=lambda i:(i[1].priority,i[1].available()),reverse=True)
                    for (url,a) in sources:
                        logging.debug('select: %s %s',url,a.data())
                    break
                #flush cache on retry
                self.last_refresh=0
                retry+=1  
        return sources

    async def fetch_lineup(self,selected_sources):
        # fetch a lineup from each source, filter/modify channel names, and merge linueps
        self.groups_cache={}
        self.streams_cache={}
        sources_fetched=set()
        for (url,a) in selected_sources:
            logging.info('lineup: fetch from %s',url)
            try:
                #fetch from selected source account, strip commas as plex does not like them
                self.groups_cache[url]=dict( (e['category_id'],upper(e['category_name'].replace(',',''))) for e in await self.xtream_request(url,a,'get_live_categories') )
                streams=self.streams_cache.setdefault(url,[])
                for s in await self.xtream_request(url,a,'get_live_streams'):
                    s['name']=upper(s['name'].replace(',',''))
                    s['url']=self.config.format % (
                        a.info['server_info']['url'], 
                        a.info['server_info']['port'], 
                        a.username, 
                        a.password,               
                        s['stream_id']
                    )      
                    streams.append(s)
                    sources_fetched.add(url)
                logging.debug('fetch: %s %s groups %s streams',url,len(self.groups_cache[url]),len(self.streams_cache[url]))
            except Exception as e:
                logging.warning('fetch: %s for %s %s %s',e,url,a.username,a.password)
                continue
        return sources_fetched

    async def compile_regex(self,k):
        crex=[]
        for p in getattr(self.config,k):
            try:
                p,s=p.split('=',1) if '=' in p else (p,'')
                logging.debug('lineup: compiling %s %s%s',k,p,'='+s if s else '')
                crex.append((re.compile(p),s))
            except Exception as e:
                logging.warning('lineup: %s compiling %s %s%s',e,k,p,'='+s if s else '')
        return crex

    async def build_lineup(self,acct=None):
        self.source_groups={}
        self.group_lineup={}
        ids={}  
        groups={}
        lineup={}
        nsources=0
        map_name_id={}
        map_id_name={}
        #get the compiled patterns. Each will be (Pattern,replace) even if replace is unused
        re_group_rename=await self.compile_regex('group_rename')
        re_groups=await self.compile_regex('groups')
        re_streams=await self.compile_regex('streams')
        re_streams_exclude=await self.compile_regex('streams_exclude')
        re_rename=await self.compile_regex('rename')
        re_replace=await self.compile_regex('replace')
        re_order=await self.compile_regex('order')
        #get the manual mappings
        try:
            map_name_id=dict(p.split('=',1) for p in self.config.map)
            map_id_name=dict((v.lower(),k) for k,v in map_name_id.items())
        except Exception as e:
            logging.warning('lineup: %s in mappings',e)
        try:
            for url in self.groups_cache.keys():
                self.source_groups[url]={}
                for i,g in self.groups_cache[url].items():
                    for p,r in re_group_rename:
                        g=p.sub(r,g)
                    #id:(renamed group, selected)
                    self.source_groups[url][i]=(g,any(p.search(g) for p,r in re_groups))
                await asyncio.sleep(0)
                #select streams by group or filter
                streams_in=[ s.copy() for s in self.streams_cache[url] if \
                    ( self.source_groups[url].get(s['category_id'],[None,None])[1] \
                    or any(p.search(upper(s['name'])) for p,r in re_streams) ) \
                    and not any(p.search(upper(s['name'])) for p,r in re_streams_exclude) ]
                await asyncio.sleep(0)
                #if auto renaming, strip longest common prefix and suffix from each selected group's streams
                if self.config.auto_rename:
                    for i,g in self.source_groups[url].items():
                        if g[1]: #if this group selected
                            gs=[s for s in streams_in if s['category_id']==i] #get streams in group
                            if gs:
                                while True:
                                    repeat=False
                                    #strip prefixes
                                    prefixes=set(s['name'].split()[0] for s in gs)
                                    for p in prefixes: 
                                        p=p+' '
                                        if sum(s['name'].startswith(p) for s in gs) >= len(gs)/self.config.auto_rename:
                                            logging.debug('lineup: autorename %s %s remove prefix %s',url,g[0],p)
                                            repeat=True
                                            for s in gs: #if a stream starts with part, remove it
                                                if s['name'].startswith(p):
                                                    s['name']=s['name'][len(p):]
                                    # if any changes made, loop to handle new
                                    await asyncio.sleep(0)
                                    if not repeat:
                                        break
                                #strip suffixes
                                while True:
                                    repeat=False
                                    suffixes=set(s['name'].split()[-1] for s in gs)
                                    for p in suffixes:
                                        p=' '+p
                                        if sum(s['name'].endswith(p) for s in gs) >= len(gs)/self.config.auto_rename:
                                            logging.debug('lineup: autorename %s %s remove suffix %s',url,g[0],p)
                                            repeat=True
                                            for s in gs: #if a stream ends with part, remove it
                                                if s['name'].endswith(p):
                                                    s['name']=s['name'][:-len(p)]
                                    # if any changes made, loop to handle new
                                    await asyncio.sleep(0)
                                    if not repeat:
                                        break
                                   
                #remove and rename streams
                streams=[]
                for s in streams_in:
                    n=upper(s['name'])
                    for p,r in re_rename:
                        n=p.sub(r,n)
                    # each stream is name, EPG ID, group name, source stream ID,
                    streams.append([
                        n,
                        s['epg_channel_id'].lower() if s['epg_channel_id'] else None,
                        self.source_groups[url].get(s['category_id'],[str(s['category_id'])])[0],
                        s['stream_id']
                    ])
                await asyncio.sleep(0)
                #replace channels without pattern if channel with pattern exists
                for p,r in re_replace:
                    replaced=set()
                    replaced.update(p.sub('',s[0]) for s in streams if p.search(s[0]))
                    #remove replaced channels
                    streams=[s for s in streams if s[0] not in replaced]
                    #rename name+pattern to name to replace channel
                    for s in streams:
                        s[0]=p.sub('',s[0])
                await asyncio.sleep(0)
                #strip any remaining leading/trailing whitespace
                for s in streams:
                    s[0]=s[0].strip()
                await asyncio.sleep(0)
                if streams: #this source is good
                    nsources+=1
                logging.debug('lineup: %s %s groups %s streams',url,len([g for g in self.source_groups[url].values() if g[1]]),len(streams))
                # build lineup by merging streams across sources
                for (name,epgid,group,streamid) in streams:
                    #set names and EPG IDs if mapped
                    if name in map_name_id:
                        logging.debug('lineup: map %s %s %s=%s',url,name,epgid,map_name_id[name].lower())
                        epgid=map_name_id[name].lower()
                    elif epgid in map_id_name:
                        logging.debug('lineup: map %s %s %s=%s',url,epgid,name,map_id_name[epgid])
                        name=map_id_name[epgid]
                    #key will be name lower/snakecased.
                    k=name.lower().replace(' ','_') 
                    #auto mapping will merge channels with different names if the epg ids match
                    if self.config.auto_map and epgid in ids:
                        if k != ids[epgid]:
                            logging.debug('lineup: automap %s %s %s=%s',url,epgid,k,ids[epgid])
                            k=ids[epgid]
                            #when autorenaming keep shortest name/key
                            if k in lineup and len(name) < len(lineup[k]['GuideName']):
                                sk=name.lower().replace(' ','_')
                                logging.debug('lineup: automap %s to %s',k,sk)
                                if sk in lineup: #merge sources if shorter key exists
                                    lineup[sk]['sources'].update(lineup[k]['sources'])
                                else: # nove to shorter key
                                    lineup[sk]=lineup[k]
                                    lineup[sk].update(GuideNumber=name,GuideName=name,GuideCategory=group)
                                del lineup[k]
                                k=sk
                    #create channel if not in lineup and add this source
                    lineup.setdefault(k, {
                                        'GuideNumber':name,
                                        'GuideName':name, 
                                        'GuideID':epgid,
                                        'GuideCategory':group,
                                        'sources':{},
                                    })['sources'][url]=streamid
                    #if existing lineup channel has no epgid, use this epgid and group
                    #(sources without epgids usually have poor grouping)
                    if epgid and not lineup[k]['GuideID']:
                        logging.debug('lineup: update %s=%s %s',k,epgid,group)
                        lineup[k].update(GuideID=epgid,GuideCategory=group)
                    # map epgid to key
                    epgid=lineup[k]['GuideID']
                    if epgid:
                        ids[epgid]=k
                    #set stream URL
                    if acct: # build limeup for single account
                        lineup[k]['URL']=self.config.format % (
                            acct.info['server_info']['url'], 
                            acct.info['server_info']['port'], 
                            acct.username, 
                            acct.password, 
                            streamid
                        )
                    else:
                        lineup[k]['URL']='http://%s:%s/stream/%s' % (self.config.server_ip,self.config.server_port,quote(k))
                await asyncio.sleep(0)
            #if set, filter to channels with EPG IDs and at least minimum sources (or manually mapped) 
            if self.config.min_sources:
                #ensure the minimum is not > num sources in case a source is down 
                min_sources=min(nsources,self.config.min_sources)
                lineup=dict((k,l) for k,l in lineup.items() if l['GuideID'] and len(l['sources'])>=min_sources or l['GuideID'] in map_id_name)
                await asyncio.sleep(0)
            # now order the final lineup
            self.lineup={}
            groups=set(l['GuideCategory']for l in lineup.values())
            for p,r in re_order+[(re.compile(''),'')]: #empty string at end will output all remaining groups
                for g in sorted(groups):
                    #if group matches pattern and has not been output
                    if g not in self.group_lineup and p.search(g):
                        #output group and mark as output
                        logging.debug('lineup: ordering group %s',g)
                        streams=dict((k,l) for k,l in lineup.items() if l['GuideCategory']==g)
                        self.lineup.update(streams)
                        self.group_lineup.setdefault(g,[]).extend(streams.values())
            await asyncio.sleep(0)
            logging.debug('lineup: %s groups, %s streams',len(self.group_lineup),len(self.lineup))
        except Exception as e:
            logging.exception(e)
        return self.group_lineup

    async def get_stream(self,k):
        # rescan if needed and return stream info
        if not self.last_rescan or self.last_rescan + self.config.lineup_cache < time.time():
            await self.rescan()
        async with self.lineup_lock:
            return self.lineup.get(k)

    async def get_xmltv(self,selected_sources):
        #fetch source XMLTV and build XMLTV for channels in lineup
        if not self.xmltv_cache:
            async with self.lineup_lock:
                ids=set(l['GuideID'] for l in self.lineup.values()) #EPG ID of channels in lineup
            self.xmltv_cache=dict(channels=[],programs=[])
            channels_out=set()
            np=sp=0
            for (url,a) in selected_sources:
                logging.info('xmltv: fetch from %s',url)
                channels_in=set()
                try:
                    xmlin=StringIO(await self.xtream_request(url,a,path='xmltv.php',raw=True))
                    # add channels in lineup that have not already been added 
                    n=sc=0
                    xmlin.seek(0)
                    for c in xmltv.read_channels(xmlin):
                        if c['id']:
                            c['id'] = c['id'].lower()
                            n+=1
                            #only add channes not already added
                            if c['id'] in ids and c['id'] not in channels_out and c['id'] not in channels_in:
                                channels_in.add(c['id'])
                                self.xmltv_cache['channels'].append(c)
                                sc+=1
                            await asyncio.sleep(0)
                    logging.debug('xmltv: fetched %s channels from %s, added %s channels'%(n,url,sc))
                    n=sp=0
                    xmlin.seek(0)
                    for p in xmltv.read_programmes(xmlin):
                        if p['channel']:
                            p['channel'] = p['channel'].lower()
                            n+=1
                            #if selected above add programs
                            if p['channel'] in channels_in:
                                self.xmltv_cache['programs'].append(p)
                                sp+=1
                            await asyncio.sleep(0)
                    logging.debug('xmltv: fetched %s programs from %s, added %s programs'%(n,url,sp))
                    del xmlin
                except Exception as e:
                    logging.warning('xmltv: %s for %s %s %s',e,url,a.username,a.password)
                #add the channels we fetched from this source
                channels_out.update(channels_in)
                np+=sp
        #generate XML
        if self.xmltv_cache:
            logging.debug('xmltv: %s channels, %s programs',len(self.xmltv_cache['channels']),len(self.xmltv_cache['programs']))
            writer=xmltv.Writer()
            for c in self.xmltv_cache['channels']:
                writer.addChannel(c)
            for p in self.xmltv_cache['programs']:
                writer.addProgramme(p)
            xmlout=BytesIO()
            writer.write(xmlout)
            xmlout.seek(0)
            return xmlout.read().decode()

    async def build_m3u(self,lineup):
        # build a playlist from lineup
        m3u=[]
        m3u.append('#EXTM3U')
        for l in lineup.values():
            m3u.append('#EXTINF:-1 group-title="%s" tvg-id="%s" tvg-name="%s",%s\n%s' % (l['GuideCategory'],l['GuideID'],l['GuideName'],l['GuideNumber'],l['URL']))
            await asyncio.sleep(0)
        return m3u

    async def rescan(self,force_rescan=None,get_xmltv=False):
        await self.config.reload()
        async with self.lineup_lock:
            #refresh account status and lineup if fetch=True, or cache expired
            if force_rescan or not self.last_rescan or self.last_rescan + self.config.lineup_cache < time.time():
                self.last_rescan=0
                self.groups_cache={}
                self.streams_cache={}
                #get lineups
                fetched = await self.fetch_lineup(await self.refresh(force_refresh=force_rescan))
                #did we fetch the minimum sources? 
                if fetched and len(fetched) >= self.config.min_sources:
                    self.last_rescan=time.time()
                else:
                    logging.warning('rescan: some lineups could not be fetched')
                self.xmltv_cache=None #clear cached XMLTV on lineup rescan 
            else:
                logging.debug('rescan: lineup cached for %ss',int(self.config.lineup_cache+self.last_rescan-time.time()))
            #build lineup
            lineup = await self.build_lineup()
        #get xmltv if requested
        if get_xmltv:
            async with self.xmltv_lock:
                return await self.get_xmltv(await self.refresh())
        else:
            return dict(
                lineup=lineup,
                groups=dict((source,[g[0] for g in groups.values()]) for source,groups in self.source_groups.items())
            )


async def main(arg,m3u=None,xml=None):
    import logging
    config=Config(os.getenv('CONFIG'))
    env=await config.reload()
    logging.basicConfig(level=config.loglevel)
    data=Data(config)
    r=parse_url(arg)
    if r: #check account, generate M3U and XMLTV for it
        url,a=r[0],Account(r[1],r[2])
        (url,a)=(await data.refresh({url:[a]}))[0]
        print (url,' '.join(str(s) for s in list(a.data().values())[:-2])) #strip off info and source
        if m3u:
            if not config.streams:
                config.streams=['']
            await data.fetch_lineup([(url,a)])
            await data.build_lineup(a)
            with open(m3u,'w') as f:
                f.write('\n'.join(await data.build_m3u(self.lineup)))
            if xml:
                await data.fetch_xmltv([(url,a)])
                with open(xml,'w') as f:
                    f.write(await data.build_xmltv())
    else: #check every account in config and remove dead ones
        config=Config(arg)
        await config.reload()
        config.check=0
        data=Data(config)
        sources=await data.refresh(limit=False)
        for url,a in sources:
            print (url,' '.join(str(s) for s in list(a.data().values())[:-2])) #strip off info and source
            if not a.active():
                await config.remove_account(url,a.username,a.password)

if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))

