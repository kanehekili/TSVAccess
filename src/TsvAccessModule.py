#!/usr/bin/env python3
# -*- coding: utf-8 -*-
'''
Created on Apr 2, 2023
Reads some input, checks with remote db and gives a sign (RED=forbidden, GREEN=acess allowed
"Zugangskontrolle auf RASPI"
@author: matze
'''
import time, socket, signal, sys,threading,argparse
import DBTools
from threading import Thread,Event
from DBTools import OSTools
from TsvDBCreator import SetUpTSVDB,Konfig,DBAccess
from datetime import datetime, date
from threading import Timer
import TsvDBCreator

'''
os.uname():
posix.uname_result(sysname='Linux', nodename='raspi3a', release='6.1.29-2-rpi-ARCH', version='#1 SMP Thu May 25 05:35:29 MDT 2023', machine='armv7l')
data[4] > armv7l
'''
# import smtplib
# from email.message import EmailMessage
OSTools.setupRotatingLogger("TSVAccess", True)
Log = DBTools.Log

import RaspiTools
from RaspiTools import RaspberryGPIO, MFRC522Reader,LED7,Clock,RaspberryFAKE


class RFIDAccessor():
    HOUR_START=8
    HOUR_END=22
    def __init__(self,args):
        self.eastereggs = [2229782266]
        self.writeTimer=None
        self.stopEvent=None
        self.configuredDevice = args.configuredDevice
        self.ntpWait = args.ntpWait
        self.ntpDeadline = None
        self.ntpGaveUp = False
        # we might use a time between 8 and 22:00self.latestLocCheck=None
        self.condLock = threading.Condition()
        self.stopEvent=Event()
        if RaspiTools.RASPI:
            self.gate = RaspberryGPIO(args.invert,args.buzz)
            self.reader = MFRC522Reader()
        else:
            self.gate = RaspberryFAKE(args.invert,args.buzz)
            self.reader = RFCUSB() 
        self.health = RaspiTools.NotReadyLight(self.gate)
        self.health.start()
        if RaspiTools.LEDS:
            self.ledCounter=LED7()
            self.ledCounter.clear()
            self.clock=Clock(self.ledCounter.tm)
            self.ledCounter.text("SYnC")  # no trustworthy time to show yet
        else:
            self.ledCounter=None
        
    
    def connect(self):
        self.dbSystem = DBAccess()
        self._waitForConnection()
        #self.db._getCursor().execute("SET SESSION MAX_STATEMENT_TIME=1000")
        self.readLocation()
        self.spawnNetControl()
        self.spawnKeepAlive()
        return self.dbSystem.isConnected(self.db)
    
    def _waitForConnection(self):
        '''Re-entrant - also the recovery path while running. Yellow keeps its
           existing meaning (no connection to the server); red+yellow means the
           network is up but the clock is not NTP synced yet.'''
        self.db = self.dbSystem.connectToDatabase()
        while True:
            if not RaspiTools.hasNetwork():
                self.health.set(False)
                self.gate.signalBrokenConnection()
            elif not self._clockUsable():
                self.health.set(True)
                self._showSyncDisplay(True)
            elif self.db.isConnected():
                break
            else:
                self.health.set(False)
                self.gate.signalBrokenConnection()
            if self.stopEvent.wait(2):
                return False
            if not self.db.isConnected():
                Log.warning("Try to reconnect to database...")
                self.db=self.dbSystem.connectToDatabase()
        self.health.set(False)
        self.ntpDeadline = None
        self.ntpGaveUp = False
        self.gate.reset()
        self._showSyncDisplay(False)
        Log.info("Accessor ready")
        return True

    def _clockUsable(self):
        '''No RTC on the Pi: before NTP syncs, every log line and every
           access_date carries the stale timestamp restored at boot. Wait at
           most ntpWait seconds, then let the door work anyway.'''
        if self.ntpWait <= 0 or RaspiTools.isTimeSynchronized():
            return True
        if self.ntpDeadline is None:
            self.ntpDeadline = time.monotonic() + self.ntpWait
            Log.warning("Clock not synchronized (%s) - waiting for NTP", datetime.now().isoformat())
        if time.monotonic() < self.ntpDeadline:
            return False
        if not self.ntpGaveUp:
            self.ntpGaveUp = True
            Log.error("NTP did not sync within %ds - timestamps are unreliable!", self.ntpWait)
        return True

    def _showSyncDisplay(self, syncing):
        if not self.ledCounter:
            return
        if syncing:
            if self.clock.ct is not None:
                self.clock.stop()
            self.ledCounter.text("SYnC")
        elif self.clock.ct is None:
            self.clock.runAsync()
        
    def readLocation(self):
        table1 = SetUpTSVDB.LOCATIONTABLE
        table2 = SetUpTSVDB.CONFIGTABLE
        if self.configuredDevice:
            client =self.configuredDevice
        else:
            client = socket.gethostname()
        fields=','.join(Konfig.FIELD_DEF)
        stmt = "select %s from %s conf join %s loc where loc.host_name='%s' and conf.config_id =loc.config order by(conf.config_id)"%(fields,table2,table1,client)
        #stmt = "select activity,paySection,groups,grace_time,mode from %s loc JOIN %s conf where loc.config_id=conf.config_id and loc.host_name='%s'"%(table1,table2,host)
        rows = self.db.select(stmt)
        if len(rows) == 0:
            raise Exception("No location data - exiting")

        self.configData = Konfig(rows)
        Log.info("Station info:%s room:%s",client,self.configData.configs[0].room) 
        for entry in self.configData.configs:
            Log.info("  %d) activity:%s paysection:%s groups:%s grace:%s weekday:%s from:%s to:%s",entry.id,entry.activity,entry.paySection,entry.groups,entry.graceTime,str(entry.weekday),str(entry.startTime),str(entry.endTime))

    def runDeamon(self):
        self.running = True
        while self.running:
            try:
                rfid = self.reader.read_id()  # int -blocking
                self.verifyAccess(rfid)  
                self.__syncWriteTimer()  
            except KeyboardInterrupt:
                Log.warnig("Exit keyinterrupt")
                return
            except Exception as ex:
                self.gate.signalAlarm()
                Log.error("Read error RFID :%s", str(ex), exc_info=1)
                self._waitForConnection()
                rfid = 0
            
            time.sleep(0.5)

    
    def verifyAccess(self, rfid):
        # we just read the number... 
        if rfid:
            if rfid in self.eastereggs:
                return self._masterCheck(rfid)
            
            #rfid & paysection must fit ->if section in PREPAID-> decrease count
            if not self.db.isConnected():
                self._waitForConnection()

            ps = Konfig.asDBString(self.configData.allPaySections())
            stmt ="SELECT id,access,flag,payuntil_date,prepaid from %s m join %s b ON m.id=b.mitglied_id where m.uuid='%s' and b.section in (%s)"%(SetUpTSVDB.MAINTABLE,SetUpTSVDB.BEITRAGTABLE,str(rfid),ps) 
            rows = self.db.select(stmt)
            if len(rows) > 0:
                # | id    | access | flag | payuntil_date       |
                res = self.validateRow(rfid, rows[0])  # highlander - we can have only one row per uuid
            else:
                res = False
                Log.info("Denied: No rows")
            if res:
                self.gate.signalAccess()
                Log.info("--- Access:%d ---", rfid)
            else:
                self.gate.signalForbidden()
                Log.info("--- Reject:%d ---", rfid)
        else:
            Log.warning("--- Invalid token %s ---", rfid)   

    def _masterCheck(self,rfid):
            Log.info("Master check %s",rfid)
            if self.ledCounter: 
                self.ledCounter.text("CHEF")
                Log.info("Displayed CHEF")
            Log.info("Test connection")
            self.db.ensureConnection()
            if self.db.isConnected():
                Log.info("Test connection OK")
                self.gate.welcome1()
            else:
                Log.warning("Test connection FAILS")
                raise Exception("Connection failed")
            Log.info("Master check done")        
        
    def __syncWriteTimer(self):
        if self.writeTimer is None:
            return
        self.writeTimer.join()
        self.writeTimer=None 
        
    def validateRow(self, rfid, row):
        if row is None or len(row) == 0:
            Log.warning("Invalid id %d",rfid)
            return False
        # get prim key from the row array
        key = row[0]
        access = row[1]
        flag = row[2]
        eolDate = row[3]
        prepaidCount=row[4]
        cEntry=self.configData.configForUserGroup(access)
        if not cEntry:
            Log.warning("No valid config at current time found for: %d in group %s",rfid,access)
            #handle as gracetime/fake checkout if already checked in today
            if self.hasCheckedInToday(key):
                Log.info("Checked in, faking grace exit")
                self.gate.tickGracetime()
                return True
            return False
        Log.info("Config: %d) %s - %s -%s",cEntry.id,cEntry.activity,cEntry.paySection,cEntry.groups)
        if not self.checkValidity(eolDate, flag, access,cEntry.groups):
            return False
        if not self.checkPrepaid(prepaidCount,cEntry.paySection): 
            return False
        # Allowd. That person needs an entry
        self.writeTimer=Timer(0, self.__forkWriteAccess, [key,prepaidCount,cEntry])
        self.writeTimer.start()
        
        return True        

    def __forkWriteAccess(self, key,prepaidCount,cEntry):
        now = datetime.now().isoformat()
        table = SetUpTSVDB.TIMETABLE
        #UPDATE? to row count in order to see whether cki or cko. Use the "pause" which part of day to select...
        stmt = "SELECT mitglied_id,access_date from %s where mitglied_id=%s AND activity='%s' AND room='%s' AND TIMESTAMPDIFF(SECOND,access_date,NOW()) <= %s"%(table,str(key),cEntry.activity,cEntry.room,str(cEntry.graceTime))
        timerows = self.db.select(stmt) 
        if len(timerows) == 0: 
            #gracetime period is over, checkout/recheck in possible
            data = []
            data.append((key, now,cEntry.activity,cEntry.room))
            self.db.insertMany(table, ('mitglied_id', 'access_date', 'activity', 'room'), data)
            if prepaidCount >0: #Dieters Sauna special
                self.voidPrepaid(key, prepaidCount,cEntry.paySection)
                self._showCounter(prepaidCount-1)
        else:
            self.gate.tickGracetime()
            Log.info("Gracetime CKI from %d origin time:%s",timerows[0][0],timerows[0][1])
            if prepaidCount >0:
                self._showCounter(prepaidCount)
    
    def checkPrepaid(self,count,paySection):
        if paySection in TsvDBCreator.PREPAID_INDICATOR:
            Log.info("Abo count: %d [%s]",count,paySection)
            return count>0
        return True

    #kann nur was aus dem PREPAID_INDICATOR sein = Sauna
    def voidPrepaid(self,mid,count,paySection):
        stmt="UPDATE %s set prepaid=%d where mitglied_id=%d and section='%s'"%(SetUpTSVDB.BEITRAGTABLE,count-1,mid,paySection)
        self.db.select(stmt) 
    
    def hasCheckedInToday(self,key):
        dx = Konfig.asDBString(self.configData.allActivities())
        table = SetUpTSVDB.TIMETABLE
        stmt = "select count(*) from %s where mitglied_id=%s and DATE(access_date) = CURDATE() and activity in (%s)"%(table,key,dx)
        rows=self.db.select(stmt)
        return rows[0][0]>0 
    
    def _showCounter(self,count):
        if not self.ledCounter:
            return
        self.clock.stop()
        self.ledCounter.number(count)
        time.sleep(3)
        self.clock.runAsync()
        
     
    def checkValidity(self, eolDate, flag, access,allowedGroups):
        if eolDate:
            now = date.today()
            if eolDate.date() < now:
                Log.warning("Member EOL")
                return False

        if flag is not None:
            if flag > 0:
                Log.warning("Member has been flagged!")
                return False
        #no access and empty group is fine
        if len(allowedGroups) == 0:
            Log.debug("Empty access group")
            return True
        if access: 
            ok = access in allowedGroups
            if not ok:
                Log.warning("Wrong group:%s in:%s", access, allowedGroups)
            return ok    
        Log.warning("None access for required group")
        return False
    
    def spawnNetControl(self):
        netCrtl = Repeater(self.stopEvent,60*15,self.__superviseConnection)
        netCrtl.daemon = True
        netCrtl.start()
    
    def spawnKeepAlive(self):
        keepalive = Repeater(self.stopEvent, 7200, self.db.pingConnection)
        keepalive.daemon = True
        keepalive.start()  
    
    def __superviseConnection(self):
        ret = self.db.pingHost()
        if not ret: 
            self.gate.signalBrokenConnection()
    
           

    def shutDown(self):
        self.health.stop()
        self.running=False
        if self.stopEvent: #None, if it couldn't even start the connection
            self.stopEvent.set() #stop ping control
        with self.condLock:            
            self.condLock.notify_all()
        self.dbSystem.close(self.db)
        if self.ledCounter:
            self.clock.stop()
            self.ledCounter.text("StOP")
            del self.ledCounter
            del self.clock #rm all TM instances!


class Repeater(Thread):
    def __init__(self,event, freq, func):
        Thread.__init__(self)
        self.stopped=event
        self.timeout=freq
        self.func = func
        
    def run(self):
        while not self.stopped.wait(self.timeout):
            self.func()
        

#Testing only - not productive:
class RFCUSB():

    def __init__(self):
        pass
    
    def read_id(self):
        text = input("USB>>")
        print("Entered:",text)
        return int(text)


'''   
def playSound(ok):
    base = os.path.dirname(os.path.abspath(__file__)) 
    # base = os.path.dirname(home)
    if ok:
        fn = base + "/sounds/good.mp3"
    else:
        fn = base + "/sounds/error.mp3"
    cmd = ["/usr/bin/mpg123", fn]
    subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).communicate()
'''


def handleSignals(*_args):
    sys.exit(1)  # -> leads to finally
    
def parse():
    parser = argparse.ArgumentParser(description="access")
    parser.add_argument('-i', dest="invert", action='store_true', help="invert gpios")
    parser.add_argument('-b', dest="buzz", action='store_true', help= "intermittent buzzer")
    parser.add_argument('-d', dest="configuredDevice", type=str, default=None, help= "pretend device (testing only)")
    parser.add_argument('-t', dest="ntpWait", type=int, default=180, help= "max seconds to wait for NTP clock sync (0=don't wait)")
    return parser.parse_args()

if __name__ == '__main__':
    global ACCESSOR
    ACCESSOR = None
    signal.signal(signal.SIGINT, handleSignals)
    signal.signal(signal.SIGTERM, handleSignals)
    signal.signal(signal.SIGHUP, handleSignals)  
    argv = sys.argv
    args = parse()
    rc = 0
    try:
        ACCESSOR = RFIDAccessor(args)
        if ACCESSOR.connect():
            ACCESSOR.runDeamon()
        else:
            Log.warning("Error not connected")
            rc = 1
    except Exception as ex:
        Log.exception("Error in main:")
        rc = 1
    except SystemExit as se:
        Log.warning("System exit")
    finally:
        if ACCESSOR:
            ACCESSOR.shutDown()
        RaspiTools.cleanup()
        Log.info("Accessor clean shut down")
    sys.exit(rc)
    # a.sendMail("das hat nicht gefunzt")
