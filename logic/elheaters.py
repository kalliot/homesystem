#!/usr/bin/env python


import os
import json
import time
from datetime import datetime
from queue import Queue, Empty
import sys
import paho.mqtt.client as mqtt 
import warnings
from setup import *


warnings.filterwarnings("ignore", category=DeprecationWarning)

disconnectedts = 0
maxConsumption = -15000

def publishError(category, code, description):
    now = int(time.time())

    jsonRec = {
        "id"      :      "error",
        "dev"     :      "elheaters",
        "ts"      :      now,
        "category":      category,
        "code"    :      code,
        "description" :  description
    }
    topic = mqtt_broker.topic_prefix + "/error/elheaters" 
    try:
        client.publish(topic, json.dumps(jsonRec), qos=0, retain=True)
    except:
        print(datetime.utcnow(), "mqtt publish of error failed")


def publishAlarm(state, dev, description):
    now = int(time.time())

    jsonRec = {
        "id"      :      "alarm",
        "dev"     :      dev,
        "source"  :      "elheaters",
        "ts"      :      now,
        "state"   :      state,
        "description" :  description
    }
    topic = mqtt_broker.topic_prefix + "/elheaters/alarm/" + dev
    try:
        client.publish(topic, json.dumps(jsonRec), qos=0, retain=True)
    except:
        print(datetime.utcnow(), "mqtt publish of error failed")

def getCurrQuart():
    now = int(time.time())
    now = int(now / 900) * 900 # round timestamp to last quart
    return datetime.utcfromtimestamp(now).strftime("%H%M")

def relayState(state):
    global mqtt_broker

    now = int(time.time())
    relaymsg = {
        'id': 'relay',
        'ts': now,
        'contact': 0,
        'state': state
    }
    setrelaytopic = mqtt_broker.topic_prefix + "/relay/boilerroom/setstate"  # here shelly1 is the name given in shellys own setup
    client.publish(setrelaytopic,json.dumps(relaymsg), qos=0) # important: dont use retain flag.


class PriceRec:
    def __init__(self):
        self.price = 0
        self.avgprice = 0
        self.notax = 0
        self.rank = 0
        self.state = 'normal'
        self.day = ''

    def fromJson(self, jsonRec):
        self.price = jsonRec['price']
        self.avgprice = jsonRec['avgprice']
        self.notax = jsonRec['notax']
        self.rank = jsonRec['rank']
        self.state = jsonRec['pricestate']
        self.day = jsonRec['day']
        self.quartstr = jsonRec['quart']

class Prices:
    def __init__(self):
        self.prices = []

    def addQuart(self, data):
        newQuart = PriceRec()
        newQuart.fromJson(data)

        if len(self.prices) > 0:
            for key, quart in enumerate(self.prices):
                if quart.quartstr == data['quart']:
                    self.prices[key] = newQuart
                    print("updated quart", data['quart'])
                    return
        self.prices.append(newQuart)
        #print("appended quart", data['quart'])

    def showPrices(self):
        for key, quart in enumerate(self.prices):
            print(key, quart.quartstr, quart.price, quart.avgprice)

    def getCurrentRank(self):
        currQuart = getCurrQuart()
        for quart in self.prices:
            if quart.quartstr == currQuart:
                return quart.rank
        return 96 # max number of quarts in a day

    # future prices until end of this day
    def showFuture(self):
        currQuart = getCurrQuart()
        print("currquart=", currQuart)
        for key, quart in enumerate(self.prices):
            if quart.quartstr > currQuart:
                print(key, quart.rank, quart.quartstr, quart.price, quart.avgprice)

    # get amount of future prices under certain rank
    def cntFutureByRank(self, limit):
        currQuart = getCurrQuart()
        cnt = 0
        for quart in self.prices:
            if quart.quartstr > currQuart and quart.rank <= limit:
                cnt += 1
        return cnt

class Electricity:
    def __init__(self, hysteresis, defaultConsumption):
        self.errReported = False
        self.receivedTs = int(time.time())
        self.defConsumption = defaultConsumption
        self.currentconsumption = defaultConsumption
        self.avgconsumption = defaultConsumption
        self.W15min = 0
        self.quart  = 0

    def setValues(self, currentconsumption, avgconsumption, W15min, quart, ts):
        self.receivedTs = ts
        self.currentconsumption = currentconsumption
        self.avgconsumption = avgconsumption
        self.W15min = W15min
        self.quart  = quart

    def verify(self, now):
        sampleDiff = int(now - self.receivedTs)
        if sampleDiff > 300:
            if self.errReported == False:
                print("Is electricity consumption reader down. It is", sampleDiff, "seconds since last sample.")
                publishError("elconsumption", 3005, "elconsumption reader fault.")
                self.currentconsumption = self.defConsumption
                self.avgconsumption = self.defConsumption
                self.errReported = True
        else:
            if self.errReported:
                publishError("elconsumption", 3006, "elconsumption reader is OK.")
            self.errReported = False

class heater:
    def __init__(self, name, shellynumber, relay, power, demand, priority):
        self.shellynumber = shellynumber
        self.name = name
        self.relay = relay
        self.power = power
        self.demand = demand # how many seconds is needed to be on during the day.
        self.priority = priority
        self.heated = 0      # how many seconds are heated, without interrupt.    
        self.changets = int(time.time())
        self.pendingTs = self.changets
        self.state = False
        self.pendingState = False # Is the state in pending: relay on / off
        self.faultstate = False
        self.changePending = False # are we waiting relay to change its state
        self.neededRank = demand / 900 # heater should be put on, when pricerank is lower than this

    # changed is used when we receive a message from relay. NOT in anywhere else
    def _changed(self, newState):
        now = int(time.time())

        if self.changePending:
            if newState == self.pendingState:
                print(datetime.utcnow(),'relay', self.name, 'resetting changePending.')
            publishAlarm(False, self.name, "relay " + self.name + " is OK.")
            self.changePending = False

        # heating has been on, and now it was taken off
        if self.state == True and newState == False:
            self.heated += now - self.changets
            print(datetime.utcnow(), self.name, "has been on", self.heated, "seconds")
        self.state = newState
        self.changets = now

    def verify(self):
        now = int(time.time())
        pendingOnTime = now - self.pendingTs

        if self.changePending and pendingOnTime > 120:
            print(datetime.utcnow(), self.name, "faultstate is reseted")
            self.changePending = False
            self.faultstate = False
            return

        if self.changePending and pendingOnTime > 5:
            print(datetime.utcnow(), self.name, "pendingstate has been on", pendingOnTime, "seconds")
            self.faultstate = True


    def change(self, newState):
        if self.state == newState:
            return

        now = int(time.time())
        diff = now - self.pendingTs

        if self.changePending:
            if diff < 5:
                 if self.pendingState == newState:
                    return # dont send if prev send is not acknowledged
            else:
                print(datetime.utcnow(),'relay', self.name, 'is not replying')

        diff = now - self.changets
        if diff < 3: 
            return # in case of bug, prevent relay glitches

        self.pendingState = newState
        relaymsg = {
            'id': 'relay',
            'contact': self.relay,
            'duration': now - self.changets,
            'state': newState
        }
        setrelaytopic = mqtt_broker.topic_prefix + "/relay/boilerroom/setstate"
        self.changePending = True
        self.pendingTs = now
        client.publish(setrelaytopic,json.dumps(relaymsg), qos=1, retain=True)
        print(datetime.utcnow(), setrelaytopic, json.dumps(relaymsg))


class Heaters:
    def __init__(self, heaters):
        self.relays = heaters

    def show(self, rank):
        print("current rank=", rank)
        print("-----------------------------")
        for relay in self.relays:
            if relay.heated > 0:
                percentage = round(100 * relay.heated / relay.demand, 2)
            else:
                percentage = 0
            print(relay.name, relay.power, relay.state, relay.neededRank, percentage)
        print("-----------------------------")

    def changedByNumber(self, number, state):
        for relay in self.relays:
            if relay.relay == number and relay.power != 0:
                print(datetime.utcnow(), "received relay msg, setting", relay.name, "to", state)
                relay._changed(state)


    def verify(self):
        for relay in self.relays:
            relay.verify()

    def setAlarms(self, state):
        for relay in self.relays:
            publishAlarm(state, relay.name, "Alarm reset.")


    def getSmallestOnTime(self, rank):
        smallestTime = 100
        ret = self.relays[0]
        found = False

        for prio in range(1,3): # always checks the smallest prio relays first, without comparing percent to others
            print(datetime.utcnow(), "checking priority", prio,"rank is", rank)
            for relay in self.relays:
                if relay.priority == prio:
                    percent = 100 * relay.heated / relay.demand
                    if percent < smallestTime and relay.state == False and rank <= relay.neededRank and relay.faultstate == False:
                        smallestTime = percent
                        ret = relay
                        found = True
            if found: # break the prio loop
                print(datetime.utcnow(), "----> smallest found is", ret.name)
                break
        return ret


    def getBiggestOnTime(self):
        biggestTime = 0
        ret = self.relays[0]
        found = False

        for prio in range(3,0,-1): # checks biggest priorities first, when taking relays off
            print(datetime.utcnow(), "checking priority", prio)
            for relay in self.relays:
                if relay.priority == prio:
                    percent = 100 * relay.heated / relay.demand
                    if percent >= biggestTime and relay.state == True:
                        biggestTime = percent
                        ret = relay
                        found = True
            if found:
                print(datetime.utcnow(), "----> biggest found is", ret.name)
                break
        return ret


    def dropOverPriced(self, rank):
        for relay in self.relays:
            if relay.neededRank < rank:
                relay.change(False)
                time.sleep(0.04)


    def startHeating(self, rank):
        relay = self.getSmallestOnTime(rank)
        if relay.power == 0:
            print(datetime.utcnow(), "no heating turned on")
        else:
            print(datetime.utcnow(), "turning", relay.name, "on", "faultstate:", relay.faultstate)
            relay.change(True)

    def stopHeating(self):
        relay = self.getBiggestOnTime()
        if relay.power == 0:
            print(datetime.utcnow(), "no heating turned off")
        else:
            print(datetime.utcnow(), "turning", relay.name, "off")
            relay.change(False)


electricity = Electricity(200, -5000) 
prices = Prices()
dummy      = heater('tyhja',   1, 0, 0,    0,       10)
livingroom = heater('olohuone',1, 0, 2000, 8 * 3600, 2)
lounge     = heater('eteinen', 1, 1, 1500, 8 * 3600, 2)
kitchen    = heater('keittio', 1, 2, 1500, 8 * 3600, 2)
boiler     = heater('varaaja', 1, 3, 3000, 5 * 3600, 1)
heaters    = Heaters([dummy, livingroom, lounge, kitchen, boiler])


def processData(msg):
    arr = msg.topic.split("/")
    item = arr[2] # NOTE: this does not work, if basetopic has slashes.

    data = json.loads(msg.payload)
    if not (data.get('id') is None):
        id = data['id']

        if id == 'elprice':
            prices.addQuart(data)
            if item != 'currentquart': # we got a specifix price. these come in batches.
                return
            else:
                heaters.dropOverPriced(prices.getCurrentRank())

        elif id == "relay":
            contact = int(data['contact'])
            # we come here atleast when somebody clicks relay states from
            # the relay buttons or from the cloud.
            heaters.changedByNumber(contact, data['state'])
            return


        elif id == "elproduction" and data['phase'] == 'all':
            electricity.setValues(int(data['power']), int(data['poweravg']), float(data['W15min']), int(data['seconds']), int(data['ts']))

        heaters.show(prices.getCurrentRank())

        elreserve = electricity.avgconsumption - maxConsumption
        print(datetime.utcnow(),"electricity reserve is", elreserve)

        if electricity.avgconsumption > maxConsumption:
            heaters.startHeating(prices.getCurrentRank())
        else: # TODO: should we have some hysteresis?
            print(datetime.utcnow(),"too much load, turning something off")
            heaters.stopHeating()



def on_message(client, userdata, message):
    msgqueue.put(message)


def on_connect(client, userdata, flags, rc):
    global mqtt_broker, disconnectedts

    if rc == 0:
        heaters.setAlarms(False)
        topics = [(mqtt_broker.topic_prefix + "/relay/+/boilerroom/state", 0),
                  (mqtt_broker.topic_prefix + "/phase/all/elproduction", 0),
                  (mqtt_broker.topic_prefix + "/elprice/#", 0)]
        client.subscribe(topics)

        if disconnectedts != 0:
            offlinetime = now - disconnectedts
            publishError("comm", 3030, "reconnected, offlinetime was " + str(offlinetime) + " sec")
    else:
        print(datetime.utcnow(),"connection failed, rc=",rc)
    disconnectedts = 0

def on_disconnect(client, userdata, rc):
    print(datetime.utcnow(),"disconnected, rc=", rc)



msgqueue = Queue(maxsize=10)


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, "heaters" + str(os.getpid()))
client.on_connect = on_connect
client.on_message = on_message

client.on_disconnect = on_disconnect
client.connect(mqtt_broker.address,port = mqtt_broker.port, keepalive=60) 
print(datetime.utcnow(), "Start")
client.loop_start()


while True:
    try:
        data = msgqueue.get(block=True, timeout=15)
        if data.payload is None:
            continue
        processData(data)

    except KeyboardInterrupt:
        client.disconnect()
        exit(0)

    except json.decoder.JSONDecodeError as e:
        print(datetime.utcnow(), "json:", e)
        print(datetime.utcnow(), data)

    except Empty:
        heaters.verify()

    except:
        raise        
