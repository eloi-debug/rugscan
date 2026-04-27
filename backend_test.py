#!/usr/bin/env python3
"""
Backend API testing for Solana Rug Scanner
Tests all endpoints with specific tokens as per requirements
"""
import requests
import sys
import time
import json
from datetime import datetime

class SolanaRugScannerTester:
    def __init__(self, base_url="https://solana-rug-scanner.preview.emergentagent.com"):
        self.base_url = base_url
        self.tests_run = 0
        self.tests_passed = 0
        self.test_results = []

    def log_test(self, name, success, details=""):
        """Log test result"""
        self.tests_run += 1
        if success:
            self.tests_passed += 1
            print(f"✅ {name}")
        else:
            print(f"❌ {name} - {details}")
        
        self.test_results.append({
            "test": name,
            "success": success,
            "details": details,
            "timestamp": datetime.now().isoformat()
        })

    def test_health_endpoint(self):
        """Test GET /api/health"""
        try:
            response = requests.get(f"{self.base_url}/api/health", timeout=30)
            
            if response.status_code == 200:
                data = response.json()
                if data.get("status") == "ok" and data.get("service") == "rugscan":
                    self.log_test("Health endpoint returns correct response", True)
                    return True
                else:
                    self.log_test("Health endpoint", False, f"Unexpected response: {data}")
                    return False
            else:
                self.log_test("Health endpoint", False, f"Status code: {response.status_code}")
                return False
                
        except Exception as e:
            self.log_test("Health endpoint", False, f"Exception: {str(e)}")
            return False

    def test_scan_usdc(self):
        """Test POST /api/scan with USDC mint"""
        mint = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        try:
            response = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": mint},
                timeout=45
            )
            
            if response.status_code == 200:
                data = response.json()
                
                # Check required fields
                checks = []
                
                # Check mint_info
                mint_info = data.get("mint_info", {})
                if mint_info.get("mint_authority") is not None and mint_info.get("freeze_authority") is not None:
                    checks.append("mint_info has authorities")
                
                # Check dexscreener liquidity
                dex = data.get("dexscreener", {})
                total_liq = dex.get("total_liquidity_usd", 0)
                if total_liq > 1000000:
                    checks.append(f"dexscreener liquidity > 1M (${total_liq:,.0f})")
                
                # Check jupiter name
                jupiter = data.get("jupiter", {})
                if jupiter.get("name") == "USD Coin":
                    checks.append("jupiter name is 'USD Coin'")
                
                # Check metadata mutability
                metadata = data.get("metadata", {})
                if "is_mutable" in metadata:
                    checks.append(f"metadata.is_mutable = {metadata['is_mutable']}")
                
                # Check risk score and checks
                risk = data.get("risk", {})
                score = risk.get("score")
                label = risk.get("label")
                risk_checks = risk.get("checks", [])
                
                if isinstance(score, (int, float)) and 0 <= score <= 100:
                    checks.append(f"risk score: {score}")
                
                if label in ["Good", "Warning", "Danger"]:
                    checks.append(f"risk label: {label}")
                
                if len(risk_checks) >= 5:
                    checks.append(f"risk checks: {len(risk_checks)} items")
                
                if len(checks) >= 5:
                    self.log_test("USDC scan returns expected data", True, "; ".join(checks))
                    return True
                else:
                    self.log_test("USDC scan", False, f"Missing fields. Got: {'; '.join(checks)}")
                    return False
            else:
                self.log_test("USDC scan", False, f"Status code: {response.status_code}")
                return False
                
        except Exception as e:
            self.log_test("USDC scan", False, f"Exception: {str(e)}")
            return False

    def test_scan_bonk(self):
        """Test POST /api/scan with BONK mint - check revoked authorities"""
        mint = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        try:
            response = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": mint},
                timeout=45
            )
            
            if response.status_code == 200:
                data = response.json()
                
                checks = []
                
                # Check mint_info authorities are null (revoked)
                mint_info = data.get("mint_info", {})
                if mint_info.get("mint_authority") is None:
                    checks.append("mint_authority is null (revoked)")
                
                if mint_info.get("freeze_authority") is None:
                    checks.append("freeze_authority is null (revoked)")
                
                # Check risk checks for authority status
                risk = data.get("risk", {})
                risk_checks = risk.get("checks", [])
                
                mint_auth_check = None
                freeze_auth_check = None
                
                for check in risk_checks:
                    if check.get("id") == "mint_authority":
                        mint_auth_check = check
                    elif check.get("id") == "freeze_authority":
                        freeze_auth_check = check
                
                if mint_auth_check and mint_auth_check.get("status") == "pass":
                    checks.append("mint_authority check status = pass")
                
                if freeze_auth_check and freeze_auth_check.get("status") == "pass":
                    checks.append("freeze_authority check status = pass")
                
                if len(checks) >= 3:
                    self.log_test("BONK scan shows revoked authorities", True, "; ".join(checks))
                    return True
                else:
                    self.log_test("BONK scan", False, f"Authority checks failed. Got: {'; '.join(checks)}")
                    return False
            else:
                self.log_test("BONK scan", False, f"Status code: {response.status_code}")
                return False
                
        except Exception as e:
            self.log_test("BONK scan", False, f"Exception: {str(e)}")
            return False

    def test_scan_popcat(self):
        """Test POST /api/scan with POPCAT mint - check holders array"""
        mint = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"
        try:
            response = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": mint},
                timeout=45
            )
            
            if response.status_code == 200:
                data = response.json()
                
                holders = data.get("holders", [])
                
                if len(holders) >= 10:
                    # Check that holders have required fields
                    valid_holders = 0
                    for holder in holders[:10]:
                        if all(field in holder for field in ["address", "owner", "pct", "label"]):
                            valid_holders += 1
                    
                    if valid_holders >= 10:
                        self.log_test("POPCAT scan returns holders array", True, 
                                    f"{len(holders)} holders with required fields")
                        return True
                    else:
                        self.log_test("POPCAT scan", False, 
                                    f"Only {valid_holders}/10 holders have required fields")
                        return False
                else:
                    self.log_test("POPCAT scan", False, 
                                f"Expected >=10 holders, got {len(holders)}")
                    return False
            else:
                self.log_test("POPCAT scan", False, f"Status code: {response.status_code}")
                return False
                
        except Exception as e:
            self.log_test("POPCAT scan", False, f"Exception: {str(e)}")
            return False

    def test_invalid_mint(self):
        """Test POST /api/scan with invalid mint - should return 400/422"""
        try:
            response = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": "not-a-mint"},
                timeout=30
            )
            
            if response.status_code in [400, 422]:
                self.log_test("Invalid mint returns 400/422", True, f"Status: {response.status_code}")
                return True
            else:
                self.log_test("Invalid mint validation", False, 
                            f"Expected 400/422, got {response.status_code}")
                return False
                
        except Exception as e:
            self.log_test("Invalid mint validation", False, f"Exception: {str(e)}")
            return False

    def test_caching(self):
        """Test caching behavior - same mint within 60s should return cached:true"""
        mint = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"  # USDC
        try:
            # First request
            response1 = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": mint},
                timeout=45
            )
            
            if response1.status_code != 200:
                self.log_test("Caching test", False, f"First request failed: {response1.status_code}")
                return False
            
            data1 = response1.json()
            cached1 = data1.get("cached", False)
            
            # Second request immediately
            response2 = requests.post(
                f"{self.base_url}/api/scan",
                json={"mint_address": mint},
                timeout=45
            )
            
            if response2.status_code != 200:
                self.log_test("Caching test", False, f"Second request failed: {response2.status_code}")
                return False
            
            data2 = response2.json()
            cached2 = data2.get("cached", False)
            
            if not cached1 and cached2:
                self.log_test("Caching works correctly", True, 
                            f"First: cached={cached1}, Second: cached={cached2}")
                return True
            else:
                self.log_test("Caching test", False, 
                            f"Expected first=false, second=true. Got first={cached1}, second={cached2}")
                return False
                
        except Exception as e:
            self.log_test("Caching test", False, f"Exception: {str(e)}")
            return False

    def run_all_tests(self):
        """Run all backend tests"""
        print("🚀 Starting Solana Rug Scanner Backend Tests")
        print(f"Testing against: {self.base_url}")
        print("=" * 60)
        
        # Run tests
        self.test_health_endpoint()
        self.test_scan_usdc()
        self.test_scan_bonk()
        self.test_scan_popcat()
        self.test_invalid_mint()
        self.test_caching()
        
        # Print summary
        print("=" * 60)
        print(f"📊 Tests completed: {self.tests_passed}/{self.tests_run} passed")
        
        if self.tests_passed == self.tests_run:
            print("🎉 All backend tests passed!")
            return True
        else:
            print(f"⚠️  {self.tests_run - self.tests_passed} tests failed")
            return False

def main():
    tester = SolanaRugScannerTester()
    success = tester.run_all_tests()
    
    # Save test results
    with open("/app/backend_test_results.json", "w") as f:
        json.dump({
            "timestamp": datetime.now().isoformat(),
            "total_tests": tester.tests_run,
            "passed_tests": tester.tests_passed,
            "success_rate": tester.tests_passed / tester.tests_run if tester.tests_run > 0 else 0,
            "results": tester.test_results
        }, f, indent=2)
    
    return 0 if success else 1

if __name__ == "__main__":
    sys.exit(main())