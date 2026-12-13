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
    setrelaytopic = mqtt_broker.topic_prefix + "/relay/shelly1/setstate"  # here shelly1 is the name given in shellys own setup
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
        print("appended quart", data['quart'])

    def showPrices(self):
        for key, quart in enumerate(self.prices):
            print(key, quart.quartstr, quart.price, quart.avgprice)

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


class ElPrice:
    def __init__(self, price):
        self.errReported = False
        self.receivedTs = int(time.time())
        self.defaultPrice = price
        self.sellprice = price
        self.taxedprice = price
        self.defaultRank = 10

    def setValues(self, sellprice, taxedprice, rank, day):
        current_quart = getCurrQuart()
        if current_quart != day:
            publishError("datetime", 1001, "current prices timestamp is not valid:" + day)
            print(datetime.utcnow(),"current prices timestamp is not valid", day, "vs", current_quart)
        else:
            self.receivedTs = int(time.time())
            self.sellprice = sellprice
            self.taxedprice = taxedprice
            self.rank = rank

    def verify(self, now):
        sampleDiff = now - self.receivedTs
        if sampleDiff > 4000:
            if self.errReported == False:
                print("Electricity price is not received", sampleDiff, "seconds since last update.")
                publishError("elprice", 3007, "background pricereader fault.")
                self.sellprice = self.defaultPrice
                self.taxedprice = self.defaultPrice
                self.errReported = True
                self.rank = self.defaultRank
        else:
            if self.errReported:
                publishError("elprice", 3008, "background pricereader is OK.")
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
        setrelaytopic = mqtt_broker.topic_prefix + "/relay/shelly" + str(self.shellynumber) + "/setstate"
        self.changePending = True
        self.pendingTs = now
        client.publish(setrelaytopic,json.dumps(relaymsg), qos=1, retain=True)
        print(datetime.utcnow(), setrelaytopic, json.dumps(relaymsg))


class Heaters:
    def __init__(self, heaters):
        self.relays = heaters

    def verify(self, now):
        for relay in self.relays:
            diff = now - relay.pendingTs
            # todo: changePendings should be reseted in reconnect.
            if relay.changePending and diff > 5: # normally relay replies in less than 20 milliseconds
                print(datetime.utcnow(),'relay', relay.name, 'number',relay.relay ,'is not alive.','changediff is', diff)
                publishError("relay", 3003, "remote relay " + relay.name + " is not alive.")
                publishAlarm(True, relay.name, "relay " + relay.name + " is not alive.")

    def changedByNumber(self, number, state):
        for relay in self.relays:
            if relay.relay == number:
                print(datetime.utcnow(), "received relay msg, setting", relay.name, "to", state)
                relay._changed(state)


    def setAlarms(self, state):
        for relay in self.relays:
            publishAlarm(state, relay.name, "Alarm reset.")


    def getSmallestOnTime(self):
        smallestTime = 100
        ret = self.relays[0]

        for relay in self.relays:
            percent = 100 * relay.heated / relay.demand
            if percent < smallestTime and relay.state == False:
                smallestTime = percent
                ret = relay
        return ret

    def getBiggestOnTime(self):
        biggestTime = 0
        ret = self.relays[0]

        for relay in self.relays:
            percent = 100 * relay.heated / relay.demand
            if percent > biggestTime and relay.state == True:
                biggestTime = percent
                ret = relay
        return ret

    # stopHeating: starts one heater, which has been off
    #              TODO: no electricity price check yet
    def startHeating(self):
        relay = getSmallestOnTime()
        relay.change(True)

    # stopHeating: stops one heater which has been on
    def stopHeating(self):
        relay = getBiggestOnTime()
        relay.change(False)


electricity = Electricity(200, -5000) 
prices = Prices()
livingroom = heater('olohuone',1, 1, 2000, 8 * 3600, 1)
lounge     = heater('eteinen', 1, 2, 1500, 8 * 3600, 1)
kitchen    = heater('keittio', 1, 3, 1500, 8 * 3600, 1)
boiler     = heater('varaaja', 1, 4, 3000, 5 * 3600, 1)
heaters    = Heaters([livingroom, lounge, kitchen, boiler])


def getJsonVar(source, name, defvalue):
    try:
        ret = source[name]
    except:
        print(datetime.utcnow(), "Warning: failed to read json variable", name)
        publishError("json", 1002, "failed to read json variable:" + name)
        return defvalue

    if ret != defvalue:
        print(datetime.utcnow(), "changed", name, "from", defvalue, "to", ret)
    return ret

def getJsonNumericVar(source, name, defvalue):
    try:
        ret = float(source[name])
    except:
        print(datetime.utcnow(), "Warning: failed to read json variable", name)
        publishError("json", 1002, "failed to read json variable:" + name)
        return defvalue

    if ret != defvalue:
        print(datetime.utcnow(), "changed", name, "from", defvalue, "to", ret)
    return ret


def processData(data):
    if not (data.get('id') is None):
        id = data['id']

        if id == 'elprice':
            prices.addQuart(data)

            #currentPrice.setValues(float(data['notax']), float(data['price']), data['rank'],data['day'])
            #if data['pricestate'] == 'low':
            #    print(datetime.utcnow(),"BOOST is active")
            #else:
            #    print(datetime.utcnow(),"BOOST is passive")

        elif id == "relay":
            contact = int(data['contact'])
            # we come here atleast when somebody clicks relay states from
            # the relay buttons or from the cloud.
            heaters.changedByNumber(contact, data['state'])

        elif id == "elproduction" and data['phase'] == 'all':
            electricity.setValues(int(data['power']), int(data['poweravg']), float(data['W15min']), int(data['seconds']), int(data['ts']))



def on_message(client, userdata, message):
    msgqueue.put(message.payload)


def on_connect(client, userdata, flags, rc):
    global mqtt_broker, disconnectedts

    if rc == 0:
        heaters.setAlarms(False)
        topics = [(mqtt_broker.topic_prefix + "/relay/+/shelly1/state", 0),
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
        if data is None:
            continue
        msg = json.loads(data)
        processData(msg)

    except KeyboardInterrupt:
        client.disconnect()
        exit(0)

    except json.decoder.JSONDecodeError as e:
        print(datetime.utcnow(), "json:", e)
        print(datetime.utcnow(), data)

    except Empty:
        prices.showFuture()

    except:
        raise        
