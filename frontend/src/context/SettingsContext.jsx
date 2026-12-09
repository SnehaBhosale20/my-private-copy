// src/context/SettingsContext.jsx — Global Settings Context for Language and Voice Command
import React, { createContext, useContext, useState, useEffect, useCallback, useRef } from "react";
import { translations, translateText } from "../utils/translations";

const SettingsContext = createContext(null);
const VALID_LANGS = new Set(["en", "hi", "mr"]);

export const TRANSLATIONS = translations;

export function SettingsProvider({ children }) {
  const [currentLanguage, setCurrentLanguageState] = useState(() => {
    if (typeof window !== "undefined") {
      const saved = localStorage.getItem("spendshield_lang");
      return VALID_LANGS.has(saved) ? saved : "en";
    }
    return "en";
  });

  const setCurrentLanguage = useCallback((lang) => {
    setCurrentLanguageState(VALID_LANGS.has(lang) ? lang : "en");
  }, []);

  const [isVoiceActive, setIsVoiceActive] = useState(false);
  const [toastMessage, setToastMessage] = useState(null);
  const toastTimerRef = useRef(null);

  useEffect(() => {
    if (typeof window !== "undefined") {
      localStorage.setItem("spendshield_lang", currentLanguage);
      document.documentElement.lang = currentLanguage;
    }
  }, [currentLanguage]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleStorage = (e) => {
      if (e.key === "spendshield_lang" && VALID_LANGS.has(e.newValue)) {
        setCurrentLanguageState(e.newValue);
      }
    };
    window.addEventListener("storage", handleStorage);
    return () => window.removeEventListener("storage", handleStorage);
  }, []);

  const showToast = useCallback((message, duration = 4000) => {
    if (toastTimerRef.current) {
      clearTimeout(toastTimerRef.current);
    }
    setToastMessage(message);
    toastTimerRef.current = setTimeout(() => {
      setToastMessage(null);
      toastTimerRef.current = null;
    }, duration);
  }, []);

  /**
   * t(key) helper function that takes an English string or key
   * and returns the translated string based on currentLanguage state.
   */
  const t = useCallback(
    (key) => {
      return translateText(key, currentLanguage);
    },
    [currentLanguage]
  );

  return (
    <SettingsContext.Provider
      value={{
        currentLanguage,
        setLanguage: setCurrentLanguage,
        isVoiceActive,
        setIsVoiceActive,
        toastMessage,
        showToast,
        t,
        translations,
      }}
    >
      {children}
    </SettingsContext.Provider>
  );
}

export function useSettings() {
  const context = useContext(SettingsContext);
  if (!context) {
    return {
      currentLanguage: "en",
      setLanguage: () => {},
      isVoiceActive: false,
      setIsVoiceActive: () => {},
      toastMessage: null,
      showToast: () => {},
      t: (key) => translateText(key, "en"),
      translations,
    };
  }
  return context;
}
