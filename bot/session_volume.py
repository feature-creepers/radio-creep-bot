"""Volume du bot dans le mélangeur de Windows (Paramètres ▸ Son ▸ Volume des applications).

Windows y garde un volume par appli, qui s'applique aussi à ce que le bot capte sur B2.
Il arrive qu'il descende tout seul sous 100 (89 constaté le 2026-11-30), et le son envoyé
sur Discord baisse d'autant. Le superviseur de la diffusion le remet donc à 100 et coupe la
sourdine si besoin. Seules les sessions audio du processus du bot sont touchées : ni Apple
Music, ni Voicemeeter, ni le routage."""
from __future__ import annotations

import ctypes
import os
from ctypes import HRESULT, POINTER, byref, c_float, c_void_p
from ctypes.wintypes import BOOL, DWORD, UINT

import comtypes
from comtypes import COMMETHOD, GUID, IUnknown  # noqa: F401  (COMMETHOD : convention comtypes)

STDMETHOD = comtypes.STDMETHOD
CLSCTX_ALL = 23
DEVICE_STATE_ACTIVE = 1
E_RENDER, E_CAPTURE = 0, 1


class ISimpleAudioVolume(IUnknown):
    _iid_ = GUID("{87CE5498-68D6-44E5-9215-6DA47EF883D8}")
    _methods_ = [
        STDMETHOD(HRESULT, "SetMasterVolume", [c_float, POINTER(GUID)]),
        STDMETHOD(HRESULT, "GetMasterVolume", [POINTER(c_float)]),
        STDMETHOD(HRESULT, "SetMute", [BOOL, POINTER(GUID)]),
        STDMETHOD(HRESULT, "GetMute", [POINTER(BOOL)]),
    ]


class IAudioSessionControl2(IUnknown):
    _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
    _methods_ = [
        # IAudioSessionControl (non utilisées : seul l'ordre compte)
        *[STDMETHOD(HRESULT, n, [c_void_p] * k) for n, k in [
            ("GetState", 1), ("GetDisplayName", 1), ("SetDisplayName", 2), ("GetIconPath", 1),
            ("SetIconPath", 2), ("GetGroupingParam", 1), ("SetGroupingParam", 2),
            ("RegisterAudioSessionNotification", 1), ("UnregisterAudioSessionNotification", 1),
        ]],
        STDMETHOD(HRESULT, "GetSessionIdentifier", [c_void_p]),
        STDMETHOD(HRESULT, "GetSessionInstanceIdentifier", [c_void_p]),
        STDMETHOD(HRESULT, "GetProcessId", [POINTER(DWORD)]),
    ]


class IAudioSessionEnumerator(IUnknown):
    _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
    _methods_ = [
        STDMETHOD(HRESULT, "GetCount", [POINTER(ctypes.c_int)]),
        STDMETHOD(HRESULT, "GetSession", [ctypes.c_int, POINTER(POINTER(IUnknown))]),
    ]


class IAudioSessionManager2(IUnknown):
    _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
    _methods_ = [
        STDMETHOD(HRESULT, "GetAudioSessionControl", [c_void_p, DWORD, c_void_p]),
        STDMETHOD(HRESULT, "GetSimpleAudioVolume", [c_void_p, DWORD, c_void_p]),
        STDMETHOD(HRESULT, "GetSessionEnumerator", [POINTER(POINTER(IAudioSessionEnumerator))]),
    ]


class IMMDevice(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        STDMETHOD(HRESULT, "Activate", [POINTER(GUID), DWORD, c_void_p, POINTER(POINTER(IUnknown))]),
    ]


class IMMDeviceCollection(IUnknown):
    _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
    _methods_ = [
        STDMETHOD(HRESULT, "GetCount", [POINTER(UINT)]),
        STDMETHOD(HRESULT, "Item", [UINT, POINTER(POINTER(IMMDevice))]),
    ]


class IMMDeviceEnumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        STDMETHOD(HRESULT, "EnumAudioEndpoints", [ctypes.c_int, DWORD, POINTER(POINTER(IMMDeviceCollection))]),
    ]


CLSID_MMDeviceEnumerator = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")


def _sessions(pid: int):
    """Volumes (ISimpleAudioVolume) des sessions audio du processus `pid`, sur toutes les
    sorties et entrées actives."""
    enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_ALL)
    for flow in (E_RENDER, E_CAPTURE):
        coll = POINTER(IMMDeviceCollection)()
        enum.EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE, byref(coll))
        n = UINT()
        coll.GetCount(byref(n))
        for i in range(n.value):
            dev = POINTER(IMMDevice)()
            coll.Item(i, byref(dev))
            unk = POINTER(IUnknown)()
            dev.Activate(byref(IAudioSessionManager2._iid_), CLSCTX_ALL, None, byref(unk))
            sessions = POINTER(IAudioSessionEnumerator)()
            unk.QueryInterface(IAudioSessionManager2).GetSessionEnumerator(byref(sessions))
            count = ctypes.c_int()
            sessions.GetCount(byref(count))
            for j in range(count.value):
                s = POINTER(IUnknown)()
                sessions.GetSession(j, byref(s))
                spid = DWORD()
                s.QueryInterface(IAudioSessionControl2).GetProcessId(byref(spid))
                if spid.value == pid:
                    yield s.QueryInterface(ISimpleAudioVolume)


def force_full_volume(pid: int | None = None) -> list[str]:
    """Remet à 100 % (et sans sourdine) les sessions audio du processus. Renvoie ce qui a été
    corrigé (liste vide si tout était déjà bon). À appeler hors de la boucle asyncio."""
    pid = os.getpid() if pid is None else pid
    fixed = []
    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    try:
        vol = None
        for vol in _sessions(pid):
            level, mute = c_float(), BOOL()
            vol.GetMasterVolume(byref(level))
            vol.GetMute(byref(mute))
            if level.value < 0.999:
                vol.SetMasterVolume(1.0, None)
                fixed.append(f"volume {level.value * 100:.0f} → 100")
            if mute.value:
                vol.SetMute(False, None)
                fixed.append("sourdine coupée")
        del vol  # libérer les objets COM avant CoUninitialize
    finally:
        comtypes.CoUninitialize()
    return fixed
