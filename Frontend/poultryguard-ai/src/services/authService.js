import axios from "axios";
import { supabase } from "./supabaseClient";
import { API_BASE_URL as API_URL } from "../config/api";


// Supabase Direct Auth Helpers
export const supabaseSignIn = async (email, password) => {
  return await supabase.auth.signInWithPassword({ email, password });
};

export const supabaseSignUp = async (email, password, metadata = {}) => {
  return await supabase.auth.signUp({
    email,
    password,
    options: { data: metadata }
  });
};

export const supabaseSignOut = async () => {
  await supabase.auth.signOut();
  sessionStorage.clear();
  localStorage.clear();
};

export const supabaseResetPassword = async (email) => {
  return await supabase.auth.resetPasswordForEmail(email);
};

// LOGIN: Authenticates via Flask Backend (which verifies Supabase Auth + PostgreSQL profile and returns JWT & Supabase session token)
export const loginUser = async ({ email, password, role }) => {
  const payload = {
    email: String(email || "").trim(),
    password,
    role,
  };

  const response = await axios.post(`${API_URL}/auth/login`, payload, {
    timeout: 45000,
  });
  return response.data;
};


// FARMER REGISTER: Server-side provisions & auto-confirms Supabase Auth user + creates PostgreSQL farmer profile
export const registerFarmer = async (data) => {
  const response = await axios.post(
    `${API_URL}/auth/register/farmer`,
    data,
    { timeout: 30000 }
  );

  return response.data;
};

// VET REGISTER: Server-side provisions & auto-confirms Supabase Auth user + creates PostgreSQL vet profile
export const registerVet = async (data) => {
  const isFormData = data instanceof FormData;
  if (isFormData) {
    const response = await axios.post(
      `${API_URL}/auth/register/vet`,
      data,
      { headers: { "Content-Type": "multipart/form-data" }, timeout: 30000 }
    );
    return response.data;
  } else {
    const response = await axios.post(`${API_URL}/auth/register/vet`, data, {
      timeout: 30000,
    });
    return response.data;
  }
};

// VENDOR REGISTER: Server-side provisions & auto-confirms Supabase Auth user + creates PostgreSQL vendor profile
export const registerVendor = async (data) => {
  const response = await axios.post(
    `${API_URL}/auth/register/vendor`,
    data,
    { timeout: 30000 }
  );

  return response.data;
};

export const completeFarmerProfile = async (data) => {
  const response = await axios.put(
    `${API_URL}/farmer/profile/complete`,
    data,
    { headers: { Authorization: `Bearer ${sessionStorage.getItem("token")}` } }
  );

  return response.data;
};

export const completeVeterinarianProfile = async (data) => {
  const response = await axios.put(
    `${API_URL}/vet/profile/complete`,
    data,
    { headers: { Authorization: `Bearer ${sessionStorage.getItem("token")}` } }
  );
  return response.data;
};
