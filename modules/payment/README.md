# Payment Module

## Overview
Payment processing and subscription management.

## Features
- Multiple payment gateways
- Subscription plans
- Transaction history
- Invoice generation
- Refund processing

## Payment Methods
- EcoCash (PayNow)
- InnBucks (PayNow)
- Bank Transfer
- Stripe (Cards)
- PayPal

## Endpoints
- `POST /payments/initiate` - Initiate payment
- `GET /payments/status/{ref}` - Check status
- `POST /payments/webhook` - Payment webhook
- `GET /payments/transactions` - Transaction history
- `GET /subscriptions` - Get subscription
- `POST /subscriptions/upgrade` - Upgrade plan

## Subscription Plans
- FREE: permanent storefront, 10 products, 50 orders, pickup and delivery
- PREMIUM: unlimited products and orders, custom branding, AI tools - $49.99/mo
- BUSINESS: $49.99 per page/store/mo with multi-store features

## Models
- PaymentTransaction
- StoreSubscription
- PackagePricing
